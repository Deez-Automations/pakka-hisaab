"""Telegram Bot API transport: same interface as whatsapp.py.

Why Telegram for the live demo: every WhatsApp provider (Meta, Twilio, Vonage) needs an SMS
code at sign-up, and those codes do not reach our +92 numbers. The WhatsApp connectors stay
in the repo; Telegram runs the SAME bot code with no sign-up.

Identity: Telegram gives a numeric user id, not a phone number. Phones join a role by opening
a secret join link (t.me/<bot>?start=<code>); the role is stored in DynamoDB (TGUSER# items).

Security
- Webhook requests must carry X-Telegram-Bot-Api-Secret-Token (set by us in setWebhook).
- Join codes are random, compared in constant time; wrong codes count toward a lockout.
- Files are fetched only from api.telegram.org; the bot token never appears in errors or logs.
"""

from __future__ import annotations

import hmac
import json
import os
import urllib.error
import urllib.request

from .whatsapp import WhatsAppError, digits

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
JOIN = {"owner": os.environ.get("TG_JOIN_OWNER", ""), "staff": os.environ.get("TG_JOIN_STAFF", ""),
        "buyer": os.environ.get("TG_JOIN_BUYER", "")}
API = "https://api.telegram.org"
MAX_MEDIA = 8_000_000


def configured() -> bool:
    return bool(TOKEN and WEBHOOK_SECRET)


def chat_key(chat_id: int) -> str:
    """Digits-only key for a chat. Private chats: the user id. Groups (negative ids): '77' + 13 digits, which can
    never collide with a user id, so the rest of the code can keep treating senders as digit strings."""
    return str(chat_id) if chat_id > 0 else "77" + str(-chat_id).zfill(13)


def _chat(to: str) -> int:
    d = digits(to)
    return -int(d[2:]) if len(d) == 15 and d.startswith("77") else int(d)


def is_group(key: str) -> bool:
    d = digits(key)
    return len(d) == 15 and d.startswith("77")


def valid_secret(header: str | None, secret: str | None = None) -> bool:
    secret = WEBHOOK_SECRET if secret is None else secret
    return bool(secret and header) and hmac.compare_digest(header.encode(), secret.encode())


def join_role(code: str, join: dict | None = None) -> str | None:
    """Which role a /start code grants (owner/staff/buyer), or None."""
    code = (code or "").strip()
    for role, want in (join or JOIN).items():
        if want and code and hmac.compare_digest(code.encode(), want.encode()):
            return role
    return None


def _clean(s: str) -> str:
    return s.replace(TOKEN, "<token>") if TOKEN else s


def _call(method: str, payload: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(f"{API}/bot{TOKEN}/{method}", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read(1_000_000))
    except urllib.error.HTTPError as e:
        raise WhatsAppError(_clean(f"telegram {method} {e.code}: {e.read(500).decode('utf-8', 'replace')}")) from None
    except urllib.error.URLError as e:
        raise WhatsAppError(_clean(f"telegram {method}: {e.reason}")) from None
    if not out.get("ok"):
        raise WhatsAppError(_clean(f"telegram {method}: {out.get('description', 'failed')}"))
    return out.get("result") or {}


def to_message(update: dict) -> tuple[dict | None, dict, str | None]:
    """Telegram update -> (message in the shape bot.py handles, {id: name}, callback_query_id)."""
    if update.get("callback_query"):
        cq = update["callback_query"]
        human = digits(str((cq.get("from") or {}).get("id", "")))
        chat = ((cq.get("message") or {}).get("chat") or {}).get("id")
        uid = chat_key(int(chat)) if chat else human
        m = {"from": uid, "human": human, "id": f"tg-{update.get('update_id')}", "type": "interactive",
             "interactive": {"button_reply": {"id": str(cq.get("data", ""))}},
             "tg_msg_id": int(((cq.get("message") or {}).get("message_id")) or 0)}
        return m, {uid: (cq.get("from") or {}).get("first_name", "")[:40]}, cq.get("id")
    msg = update.get("message")
    ctype = (msg or {}).get("chat", {}).get("type")
    if not msg or ctype not in ("private", "group", "supergroup"):
        return None, {}, None  # channels ignored
    frm = msg.get("from") or {}
    if frm.get("is_bot"):
        return None, {}, None
    human = digits(str(frm.get("id", "")))
    uid = human if ctype == "private" else chat_key(int(msg["chat"]["id"]))
    m: dict = {"from": uid, "human": human, "id": f"tg-{update.get('update_id')}",
               "tg_msg_id": int(msg.get("message_id") or 0)}
    if msg.get("migrate_to_chat_id"):  # group upgraded to supergroup: same chat, new id
        m["type"], m["moved_to"] = "migrated", chat_key(int(msg["migrate_to_chat_id"]))
        return m, {}, None
    if ctype != "private" and (msg.get("new_chat_members") or msg.get("group_chat_created")):
        m["type"] = "joined"
        return m, {uid: (frm.get("first_name") or "")[:40]}, None
    doc = msg.get("document") or {}
    if msg.get("photo"):
        best = max(msg["photo"], key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))
        m["type"], m["image"] = "image", {"id": best.get("file_id", ""), "caption": msg.get("caption") or ""}
    elif doc and str(doc.get("mime_type", "")).startswith("image/"):
        m["type"], m["image"] = "image", {"id": doc.get("file_id", ""), "caption": msg.get("caption") or ""}
    elif msg.get("voice") or msg.get("audio"):
        a = msg.get("voice") or msg.get("audio")
        m["type"], m["audio"] = "audio", {"id": a.get("file_id", ""), "duration": int(a.get("duration") or 0)}
    elif "text" in msg:
        body = msg["text"]
        if body.startswith("/") and "@" in body.split()[0]:  # "/start@Pakka_Hisaab_bot" in groups
            body = body.split()[0].split("@")[0] + body[len(body.split()[0]):]
        m["type"], m["text"] = "text", {"body": body}
    else:
        m["type"] = "other"
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)[:40]
    return m, {uid: name}, None


def _sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def download_file(file_id: str) -> bytes:
    """Any file (voice notes) by id, size-capped; only from api.telegram.org."""
    info = _call("getFile", {"file_id": file_id})
    path = str(info.get("file_path", ""))
    if not path or ".." in path or int(info.get("file_size") or 0) > MAX_MEDIA:
        raise WhatsAppError("file not available or too large")
    try:
        with urllib.request.urlopen(f"{API}/file/bot{TOKEN}/{path}", timeout=30) as r:
            data = r.read(MAX_MEDIA + 1)
    except urllib.error.URLError:
        raise WhatsAppError("telegram file download failed") from None
    if len(data) > MAX_MEDIA:
        raise WhatsAppError("file too large")
    return data


def send_voice(to: str, mp3: bytes, caption: str = "", buttons: list[tuple[str, str]] | None = None) -> dict:
    """Voice note (MP3) with the same words as a caption, optionally with buttons. Multipart upload."""
    import uuid
    b = "----pakka" + uuid.uuid4().hex
    fields = {"chat_id": str(_chat(to)), "caption": caption[:1000]}
    if buttons:
        fields["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": i[:64]}]
                                                                 for i, t in buttons[:3]]})
    body = b"".join(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
                    for k, v in fields.items())
    body += (f"--{b}\r\nContent-Disposition: form-data; name=\"voice\"; filename=\"ayesha.mp3\"\r\n"
             f"Content-Type: audio/mpeg\r\n\r\n").encode() + mp3 + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"{API}/bot{TOKEN}/sendVoice", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read(1_000_000))
    except urllib.error.HTTPError as e:
        raise WhatsAppError(_clean(f"telegram sendVoice {e.code}: {e.read(500).decode('utf-8', 'replace')}")) from None
    except urllib.error.URLError as e:
        raise WhatsAppError(_clean(f"telegram sendVoice: {e.reason}")) from None
    if not out.get("ok"):
        raise WhatsAppError(_clean(f"telegram sendVoice: {out.get('description', 'failed')}"))
    return out.get("result") or {}


def send_action(to: str, action: str = "typing") -> None:
    """'typing' / 'record_voice' indicator while Ayesha works; never blocks the reply."""
    try:
        _call("sendChatAction", {"chat_id": _chat(to), "action": action}, timeout=5)
    except WhatsAppError:
        pass


def download_media(file_id: str) -> tuple[bytes, str]:
    info = _call("getFile", {"file_id": file_id})
    path = str(info.get("file_path", ""))
    if not path or ".." in path or int(info.get("file_size") or 0) > MAX_MEDIA:
        raise WhatsAppError("file not available or too large")
    try:
        with urllib.request.urlopen(f"{API}/file/bot{TOKEN}/{path}", timeout=30) as r:
            data = r.read(MAX_MEDIA + 1)
    except urllib.error.URLError:
        raise WhatsAppError("telegram file download failed") from None
    if len(data) > MAX_MEDIA:
        raise WhatsAppError("media too large")
    fmt = _sniff(data)
    if not fmt:
        raise WhatsAppError("unsupported media type")
    return data, fmt


def send_text(to: str, text: str) -> dict:
    return _call("sendMessage", {"chat_id": _chat(to), "text": text[:4000],
                                 "link_preview_options": {"is_disabled": True}})


def send_buttons(to: str, text: str, buttons: list[tuple[str, str]]) -> dict:
    kb = [[{"text": title, "callback_data": bid[:64]}] for bid, title in buttons[:3]]
    return _call("sendMessage", {"chat_id": _chat(to), "text": text[:4000],
                                 "reply_markup": {"inline_keyboard": kb}, "link_preview_options": {"is_disabled": True}})


def clear_messages(to: str, upto_id: int, back: int = 400) -> None:
    """Delete this private chat's recent messages, both sides (Telegram allows it for messages under 48 hours
    old). Message ids in a private chat are sequential, so a range covers everything; missing ids are skipped."""
    chat = _chat(to)
    ids = list(range(max(1, upto_id - back), upto_id + 1))
    for i in range(0, len(ids), 100):
        try:
            _call("deleteMessages", {"chat_id": chat, "message_ids": ids[i:i + 100]}, timeout=10)
        except WhatsAppError:
            pass


def answer_callback(cq_id: str) -> None:
    try:
        _call("answerCallbackQuery", {"callback_query_id": cq_id}, timeout=5)
    except WhatsAppError:
        pass  # only stops the button spinner; never block the update on it


def setup(base_url: str) -> dict:
    """Run inside AWS (Telegram is blocked from our PCs): point the bot at our webhook."""
    me = _call("getMe", {})
    _call("setWebhook", {"url": base_url.rstrip("/") + "/telegram", "secret_token": WEBHOOK_SECRET,
                         "allowed_updates": ["message", "callback_query"], "drop_pending_updates": True})
    _call("setMyCommands", {"commands": [{"command": "today", "description": "Today's numbers (owner)"},
                                         {"command": "reminders", "description": "Approve payment reminders (owner)"}]})
    info = _call("getWebhookInfo", {})
    return {"username": me.get("username"), "webhook_set": bool(info.get("url")),
            "pending": info.get("pending_update_count"), "last_error": info.get("last_error_message")}
