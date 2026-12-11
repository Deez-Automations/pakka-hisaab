"""WhatsApp Cloud API client: webhook signature check, media download, sending.

Security
- Every webhook POST must carry X-Hub-Signature-256 = HMAC-SHA256(raw body, app secret).
  Unsigned or wrongly signed requests are dropped before any parsing.
- Media is fetched only from Meta's own hosts, capped in size.
- Secrets come from Lambda environment variables (encrypted at rest), never from the repo.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request

GRAPH = "https://graph.facebook.com/" + os.environ.get("WA_GRAPH_VERSION", "v23.0")
TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
APP_SECRET = os.environ.get("META_APP_SECRET", "")
VERIFY_TOKEN = os.environ.get("WA_VERIFY_TOKEN", "")
MAX_MEDIA = 8_000_000
MEDIA_HOSTS = (".fbsbx.com", ".facebook.com", ".whatsapp.net", ".fbcdn.net")
MIME_FMT = {"image/jpeg": "jpeg", "image/jpg": "jpeg", "image/png": "png", "image/webp": "webp"}


class WhatsAppError(Exception):
    pass


def configured() -> bool:
    return bool(TOKEN and PHONE_ID and APP_SECRET)


def digits(n: str | None) -> str:
    return "".join(c for c in (n or "") if c.isdigit())


def valid_signature(raw: bytes, header: str | None, secret: str | None = None) -> bool:
    secret = APP_SECRET if secret is None else secret
    if not secret or not header or not header.startswith("sha256="):
        return False
    mac = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, header[len("sha256="):])


def verify_challenge(params: dict) -> str | None:
    """GET /webhook handshake: return the challenge only if our verify token matches."""
    if params.get("hub.mode") != "subscribe" or not VERIFY_TOKEN:
        return None
    if hmac.compare_digest(str(params.get("hub.verify_token", "")), VERIFY_TOKEN):
        return str(params.get("hub.challenge", ""))[:200]
    return None


def _call(url: str, payload: dict | None = None, raw: bool = False, timeout: int = 20):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(MAX_MEDIA + 1)
    except urllib.error.HTTPError as e:
        detail = e.read(2000).decode("utf-8", "replace")
        raise WhatsAppError(f"{e.code}: {detail}") from None
    if len(data) > MAX_MEDIA:
        raise WhatsAppError("media too large")
    return data if raw else json.loads(data or b"{}")


def download_media(media_id: str) -> tuple[bytes, str]:
    """Returns (bytes, fmt). Only images we can read; only from Meta's hosts."""
    meta = _call(f"{GRAPH}/{urllib.parse.quote(media_id)}")
    fmt = MIME_FMT.get(str(meta.get("mime_type", "")).split(";")[0].strip().lower())
    if not fmt:
        raise WhatsAppError(f"unsupported media type {meta.get('mime_type')}")
    url = meta.get("url", "")
    host = urllib.parse.urlparse(url).hostname or ""
    if not url.startswith("https://") or not host.endswith(MEDIA_HOSTS):
        raise WhatsAppError("unexpected media host")
    return _call(url, raw=True), fmt


def send_text(to: str, text: str) -> dict:
    return _call(f"{GRAPH}/{PHONE_ID}/messages", {
        "messaging_product": "whatsapp", "to": digits(to), "type": "text",
        "text": {"body": text[:4000], "preview_url": False}})


def send_buttons(to: str, text: str, buttons: list[tuple[str, str]]) -> dict:
    """Up to 3 reply buttons; titles max 20 characters (Meta's limit)."""
    return _call(f"{GRAPH}/{PHONE_ID}/messages", {
        "messaging_product": "whatsapp", "to": digits(to), "type": "interactive",
        "interactive": {"type": "button", "body": {"text": text[:1024]},
                        "action": {"buttons": [{"type": "reply", "reply": {"id": bid[:256], "title": title[:20]}}
                                               for bid, title in buttons[:3]]}}})
