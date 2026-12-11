"""Voice notes in and out, all on AWS.

In:  Telegram voice note (OGG Opus) -> decoded to 16 kHz WAV in the Lambda (PyAV, pinned layer)
     -> Mistral Voxtral Small on Amazon Bedrock (speech -> Roman Urdu text, numbers as digits).
     Why not Amazon Transcribe: this account's Free plan blocks it (organization SCP), and it has no
     Urdu model anyway. Voxtral, tested 12 Dec on Roman Urdu speech: every number came back right.
Out: Amazon Polly, voice Kajal (hi-IN neural, bilingual: reads Roman Urdu in Latin script).
     Numbers become Roman Urdu words by CODE (numwords), so the voice says exactly the verified
     number (lakh / hazaar / sau), never a model's paraphrase of it.
The audio itself is not stored; the transcript lives in that phone's chat memory only.
"""

from __future__ import annotations

import io
import os
import re
import wave

import boto3

from . import numwords

REGION = "ap-southeast-2"
STT_MODEL = "mistral.voxtral-small-24b-2507"
MAX_SECONDS = 90
_br = _polly = None

STT_PROMPT = ("Transcribe this voice note exactly as spoken. The speaker is Pakistani and speaks Urdu, Punjabi-"
              "flavoured Urdu or English (Urdu may sound like Hindi). Punjabi or Pashto may also be spoken: transcribe what is said, in Latin letters. Write it in Roman Urdu using Latin letters only "
              "(never Urdu or Devanagari script), keep English words as English, and write every number as digits. "
              "{vocab}If a word is unclear, write [unclear]. Output only the transcript.")


class VoiceError(Exception):
    pass


def ogg_to_wav(data: bytes, rate: int = 16000) -> tuple[bytes, float]:
    """Decode any container/codec FFmpeg knows (Telegram: OGG Opus) to mono 16-bit WAV. Returns (wav, seconds)."""
    import av  # Lambda layer (PyAV 19.0.2, pinned and hash-checked); imported only for voice notes

    out = io.BytesIO()
    w = wave.open(out, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(rate)
    samples = 0
    with av.open(io.BytesIO(data)) as inp:
        rs = av.AudioResampler(format="s16", layout="mono", rate=rate)
        for frame in inp.decode(audio=0):
            for f in rs.resample(frame):
                w.writeframes(bytes(f.planes[0])[: f.samples * 2])
                samples += f.samples
                if samples > rate * MAX_SECONDS:
                    raise VoiceError("too long")
        for f in rs.resample(None):
            w.writeframes(bytes(f.planes[0])[: f.samples * 2])
            samples += f.samples
    w.close()
    return out.getvalue(), samples / rate


def transcribe(audio: bytes, fmt: str, items: list[str] | None = None, parties: list[str] | None = None) -> str:
    """fmt: 'wav' or 'mp3' (what Voxtral accepts on Bedrock). Shop words and this business's party names are
    given as hints: tested 12 Dec, they turn 'podi' back into 'PPCO' and fix party names."""
    words = ["bori/bag", "udhaar", "baqi", "wasooli", "jama", "cash", "bank", "rate", "wali", "sawa", "saadhe",
             "paune", "dedh", "dhai", "peti", "khokha", "ditta", "por"] + (items or [])
    vocab = f"Words you may hear: {', '.join(words)}. " + (f"Customer names: {', '.join(parties[:30])}. " if parties else "")
    global _br
    _br = _br or boto3.client("bedrock-runtime", region_name=REGION)
    r = _br.converse(modelId=STT_MODEL, messages=[{"role": "user", "content": [
        {"audio": {"format": fmt, "source": {"bytes": audio}}}, {"text": STT_PROMPT.format(vocab=vocab)}]}],
        inferenceConfig={"maxTokens": 600, "temperature": 0})
    return "".join(b.get("text", "") for b in r["output"]["message"]["content"]).strip()


_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]


def speakable(text: str) -> str:
    """Text for the voice: no links, dates as '23 December', every number as Roman Urdu words."""
    t = re.sub(r"https?://\S+", "", text)
    t = re.sub(r"(\d{4})-(\d{2})-(\d{2})", lambda m: f"{int(m.group(3))} {_MONTHS[int(m.group(2)) - 1]}"
               if 1 <= int(m.group(2)) <= 12 else m.group(0), t)

    def num(m):
        n = int(m.group(2).replace(",", ""))
        words = numwords.int_to_roman_urdu(n) if n < 10**12 else m.group(2)
        return words + (" rupay" if m.group(1) else "")
    t = re.sub(r"(Rs\.?\s*|PKR\s*)?(\d[\d,]*)", num, t)
    t = t.replace(" @ ", " ke rate par ").replace("@", " ke rate par ").replace(" x ", " guna ")
    t = re.sub(r"[*_#>`|]", " ", t).replace("\n", ". ")
    return re.sub(r"\s+", " ", re.sub(r"(\.\s*){2,}", ". ", t)).strip()[:2500]


VOICE_ID = os.environ.get("PAKKA_VOICE", "Kajal")
VOICE_ENGINE = os.environ.get("PAKKA_VOICE_ENGINE", "neural")  # Polly is the backup voice (Kajal neural)

# ElevenLabs: the main voice when a key is set. Plain HTTPS (no SDK). Free plan: 10,000 credits a month,
# so replies are capped in length and count per day; anything over the cap uses Polly.
EL_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
EL_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "")
EL_MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_v4")
EL_MAX_CHARS = 450          # per reply
EL_PER_DAY = 25             # replies per day across the bot (about 10,000 characters a month)


def eleven(text: str, voice_id: str | None = None) -> bytes:
    import json as _json
    import urllib.request
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id or EL_VOICE}?output_format=mp3_44100_128",
        data=_json.dumps({"text": text[:EL_MAX_CHARS], "model_id": EL_MODEL}).encode(), method="POST",
        headers={"xi-api-key": EL_KEY, "Content-Type": "application/json", "Accept": "audio/mpeg"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(5_000_000)
    if data[:3] != b"ID3" and data[:2] != b"\xff\xfb" and data[:1] != b"\xff":
        raise VoiceError("elevenlabs did not return mp3")
    return data


URDU_PROMPT = """Rewrite this message in Urdu script (Nastaliq letters) exactly as a warm young Pakistani woman would
say it in a voice note. Rules:
- Keep EVERY number exactly as written, in digits (do not convert, add, drop or change any number). Keep "Rs" before
  amounts as "Rs".
- Keep product codes (PPCO, HDPE, LDPE, PP Raffia) in Latin letters.
- Make it sound alive with punctuation only: commas for small pauses, "..." for a soft pause, "!" where it is warm,
  "?" on questions. No brackets or tags.
- Leave out links, IDs and PINs. No emojis.
Output only the Urdu text."""


def _digits_in(text: str) -> list[int]:
    return sorted(int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", text))


def to_urdu_script(text: str) -> str | None:
    """Roman Urdu reply -> Urdu script for the voice. The model only transliterates; CODE then says every number
    (numwords.int_to_urdu_script) and rejects the result if any number was added, dropped or changed."""
    global _br
    _br = _br or boto3.client("bedrock-runtime", region_name=REGION)
    t = re.sub(r"https?://\S+", "", text)
    t = re.sub(r"(\d{4})-(\d{2})-(\d{2})", lambda m: f"{int(m.group(3))} {_MONTHS[int(m.group(2)) - 1]}"
               if 1 <= int(m.group(2)) <= 12 else m.group(0), t)
    r = _br.converse(modelId="au.anthropic.claude-sonnet-4-6", system=[{"text": URDU_PROMPT}],
                     messages=[{"role": "user", "content": [{"text": t[:1500]}]}],
                     inferenceConfig={"maxTokens": 800, "temperature": 0.3})
    ur = "".join(b.get("text", "") for b in r["output"]["message"]["content"]).strip()
    if not ur or _digits_in(ur) != _digits_in(t):
        return None

    def num(m):
        return numwords.int_to_urdu_script(int(m.group(2).replace(",", ""))) + (" روپے" if m.group(1) else "")
    return re.sub(r"(Rs\.?\s*|PKR\s*)?(\d[\d,]*)", num, ur)[:EL_MAX_CHARS]


def speak(text: str, voice_id: str | None = None, engine: str | None = None) -> bytes:
    global _polly
    if EL_KEY and EL_VOICE and not voice_id:
        from . import store
        try:
            if store.flag("premium_voice", True) and store.rate_ok("elevenlabs", EL_PER_DAY):
                said = to_urdu_script(text) or speakable(text)
                audio = eleven(said)
                store.add_chars(len(said[:EL_MAX_CHARS]))
                return audio
        except Exception as ex:  # quota, network, bad voice: never go silent
            store.add_event("voice_reply_failed", {"by": "system", "error": f"elevenlabs: {str(ex)[:200]}"})
    _polly = _polly or boto3.client("polly", region_name=REGION)
    kw = dict(VoiceId=voice_id or VOICE_ID, LanguageCode="hi-IN", OutputFormat="mp3", Text=speakable(text))
    try:
        r = _polly.synthesize_speech(Engine=engine or VOICE_ENGINE, **kw)
    except Exception:  # any engine/voice problem: fall back to the proven neural voice
        r = _polly.synthesize_speech(Engine="neural", **{**kw, "VoiceId": "Kajal"})
    return r["AudioStream"].read()
