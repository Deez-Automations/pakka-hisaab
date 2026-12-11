"""Vonage Messages API (WhatsApp sandbox) transport: same interface as whatsapp.py.

Chosen because sign-up can be verified by phone CALL (SMS codes do not reach our +92 numbers).

Security
- The inbound webhook lives at a secret path (/vonage/<random token>); any other path is 404.
- If Vonage sends a signed JWT (Authorization: Bearer ...), it must verify: HS256 with the
  account signature secret, and payload_hash must equal SHA-256 of the raw body.
- Media is fetched only over HTTPS from Vonage hosts, size-capped, type-sniffed. Credentials
  are sent only to *.nexmo.com / *.vonage.com and never along a redirect.
- Sandbox limits (Vonage docs): 100 messages/month, 1 message/second. We pace sends.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .whatsapp import WhatsAppError, digits

KEY = os.environ.get("VONAGE_API_KEY", "")
SECRET = os.environ.get("VONAGE_API_SECRET", "")
SIG_SECRET = os.environ.get("VONAGE_SIGNATURE_SECRET", "")
FROM = digits(os.environ.get("VONAGE_WHATSAPP_FROM", ""))
PATH_TOKEN = os.environ.get("VONAGE_WEBHOOK_TOKEN", "")
API = os.environ.get("VONAGE_MESSAGES_URL", "https://messages-sandbox.nexmo.com/v1/messages")
MAX_MEDIA = 8_000_000
CRED_HOSTS = (".nexmo.com", ".vonage.com")
MEDIA_HOSTS = CRED_HOSTS + (".vonage.cloud", ".amazonaws.com")
_last_send = [0.0]


def configured() -> bool:
    return bool(KEY and SECRET and FROM and PATH_TOKEN)


def path_ok(path: str, token: str | None = None) -> bool:
    token = PATH_TOKEN if token is None else token
    if not token or not path.startswith("/vonage/"):
        return False
    got = path[len("/vonage/"):].split("/", 1)[0]
    return hmac.compare_digest(got.encode(), token.encode())


def _b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def valid_jwt(auth_header: str | None, raw: bytes, secret: str | None = None, now: float | None = None) -> bool:
    """Vonage signed webhook: 'Bearer <HS256 JWT>' with payload_hash = sha256(raw body)."""
    secret = SIG_SECRET if secret is None else secret
    if not secret or not auth_header or not auth_header.startswith("Bearer "):
        return False
    try:
        h64, p64, s64 = auth_header[7:].strip().split(".")
        header, claims = json.loads(_b64url(h64)), json.loads(_b64url(p64))
        if header.get("alg") != "HS256":
            return False
        mac = hmac.new(secret.encode(), f"{h64}.{p64}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(mac, _b64url(s64)):
            return False
        ph = claims.get("payload_hash")
        if ph and not hmac.compare_digest(ph.lower(), hashlib.sha256(raw).hexdigest()):
            return False
        iat = int(claims.get("iat", 0))
        return abs((now or time.time()) - iat) < 3600
    except (ValueError, TypeError, json.JSONDecodeError):
        return False


def to_message(b: dict) -> tuple[dict, dict]:
    """Vonage inbound JSON -> (message in the shape bot.py handles, {number: profile name})."""
    sender = digits(b.get("from") if isinstance(b.get("from"), str) else (b.get("from") or {}).get("number"))
    m: dict = {"from": sender, "id": "vg-" + str(b.get("message_uuid", ""))}
    t = b.get("message_type")
    if t in ("image", "file"):
        media = b.get(t) or {}
        m["type"] = "image"
        m["image"] = {"id": media.get("url", ""), "caption": media.get("caption") or media.get("name") or ""}
    elif t == "reply":
        m["type"] = "interactive"
        m["interactive"] = {"button_reply": {"id": (b.get("reply") or {}).get("id", "")}}
    elif t == "button":
        m["type"] = "text"
        m["text"] = {"body": (b.get("button") or {}).get("text") or (b.get("button") or {}).get("payload") or ""}
    elif t in ("audio", "video"):
        m["type"] = "audio"
    else:
        m["type"] = "text"
        m["text"] = {"body": b.get("text") if isinstance(b.get("text"), str) else ""}
    return m, {sender: str((b.get("profile") or {}).get("name", ""))[:40]}


def _sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _basic() -> str:
    return "Basic " + base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()


def _host_ok(url: str, hosts: tuple) -> bool:
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" and bool(u.hostname) and u.hostname.endswith(hosts)


def _get(url: str, auth: bool) -> bytes:
    headers = {"Authorization": _basic()} if auth else {}
    try:
        with _opener.open(urllib.request.Request(url, headers=headers), timeout=20) as r:
            data = r.read(MAX_MEDIA + 1)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 307, 308):
            loc = e.headers.get("Location", "")
            if not _host_ok(loc, MEDIA_HOSTS):
                raise WhatsAppError("unexpected media redirect host") from None
            return _get(loc, auth=False)  # never forward credentials
        raise WhatsAppError(f"media {e.code}") from None
    if len(data) > MAX_MEDIA:
        raise WhatsAppError("media too large")
    return data


def download_media(url: str) -> tuple[bytes, str]:
    if not _host_ok(url, MEDIA_HOSTS):
        raise WhatsAppError(f"unexpected media host {urllib.parse.urlparse(url).hostname}")
    try:
        data = _get(url, auth=False)  # standard inbound media: unique URL, valid 48h
    except WhatsAppError as e:
        if not (str(e) in ("media 401", "media 403") and _host_ok(url, CRED_HOSTS)):
            raise
        data = _get(url, auth=True)
    fmt = _sniff(data)
    if not fmt:
        raise WhatsAppError("unsupported media type")
    return data, fmt


def send_text(to: str, text: str) -> dict:
    wait = 1.1 - (time.time() - _last_send[0])  # sandbox: 1 message per second
    if wait > 0:
        time.sleep(wait)
    body = json.dumps({"from": FROM, "to": digits(to), "channel": "whatsapp", "message_type": "text",
                       "text": text[:4000]}).encode()
    req = urllib.request.Request(API, data=body, method="POST",
                                 headers={"Authorization": _basic(), "Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise WhatsAppError(f"{e.code}: {e.read(1000).decode('utf-8', 'replace')}") from None
    finally:
        _last_send[0] = time.time()


def send_buttons(to: str, text: str, buttons: list[tuple[str, str]]) -> dict:
    replies = " or ".join(f"'{title.lower()}'" for _, title in buttons)
    return send_text(to, f"{text}\nReply {replies}.")
