"""Twilio WhatsApp (sandbox) transport: same interface as whatsapp.py, no Facebook needed.

Security
- Every webhook POST must carry X-Twilio-Signature = base64(HMAC-SHA1(auth token,
  exact URL + sorted form params)). Anything else is dropped before parsing.
- Media: we send our credentials only to api.twilio.com and follow the redirect to
  Twilio's CDN WITHOUT credentials, and only to Twilio hosts.
- Buttons are not available in the sandbox, so they are rendered as "reply with ..." text.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .whatsapp import MIME_FMT, WhatsAppError, digits

SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
AUTH = os.environ.get("TWILIO_AUTH_TOKEN", "")
FROM = digits(os.environ.get("TWILIO_WHATSAPP_FROM", ""))
API = "https://api.twilio.com/2010-04-01"
MAX_MEDIA = 8_000_000
CDN_HOSTS = (".twilio.com", ".twiliocdn.com", ".twilio-cdn.com", ".amazonaws.com")


def configured() -> bool:
    return bool(SID and AUTH and FROM)


def valid_signature(url: str, params: dict, header: str | None, token: str | None = None) -> bool:
    token = AUTH if token is None else token
    if not token or not header:
        return False
    s = url + "".join(k + params[k] for k in sorted(params))
    mac = base64.b64encode(hmac.new(token.encode(), s.encode("utf-8"), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(mac, header)


def to_message(params: dict) -> dict:
    """Twilio form -> the message shape bot.py handles (same as Meta's)."""
    m = {"from": digits(params.get("WaId") or params.get("From", "")), "id": params.get("MessageSid", "")}
    if int(params.get("NumMedia", "0") or 0) > 0:
        m["type"] = "image"
        m["image"] = {"id": params.get("MediaUrl0", ""), "mime_type": params.get("MediaContentType0", ""),
                      "caption": params.get("Body", "")}
    else:
        m["type"] = "text"
        m["text"] = {"body": params.get("Body", "")}
    return m


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_basic = "Basic " + base64.b64encode(f"{SID}:{AUTH}".encode()).decode()


def _read(resp) -> bytes:
    data = resp.read(MAX_MEDIA + 1)
    if len(data) > MAX_MEDIA:
        raise WhatsAppError("media too large")
    return data


def download_media(media_url: str) -> tuple[bytes, str]:
    u = urllib.parse.urlparse(media_url)
    if u.scheme != "https" or u.hostname != "api.twilio.com":
        raise WhatsAppError("unexpected media url")
    req = urllib.request.Request(media_url, headers={"Authorization": _basic})
    try:
        with _opener.open(req, timeout=20) as r:
            data, ctype = _read(r), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 307, 308):
            raise WhatsAppError(f"media {e.code}") from None
        loc = e.headers.get("Location", "")
        host = urllib.parse.urlparse(loc).hostname or ""
        if not loc.startswith("https://") or not host.endswith(CDN_HOSTS):
            raise WhatsAppError("unexpected media host") from None
        with urllib.request.urlopen(loc, timeout=20) as r:  # no credentials to the CDN
            data, ctype = _read(r), r.headers.get("Content-Type", "")
    fmt = MIME_FMT.get(ctype.split(";")[0].strip().lower())
    if not fmt:
        raise WhatsAppError(f"unsupported media type {ctype}")
    return data, fmt


def send_text(to: str, text: str) -> dict:
    body = urllib.parse.urlencode({"From": f"whatsapp:+{FROM}", "To": f"whatsapp:+{digits(to)}",
                                   "Body": text[:1500]}).encode()
    req = urllib.request.Request(f"{API}/Accounts/{SID}/Messages.json", data=body, method="POST",
                                 headers={"Authorization": _basic,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise WhatsAppError(f"{e.code}: {e.read(1000).decode('utf-8', 'replace')}") from None


def send_buttons(to: str, text: str, buttons: list[tuple[str, str]]) -> dict:
    replies = " or ".join(f"'{title.lower()}'" for _, title in buttons)
    return send_text(to, f"{text}\nReply {replies}.")
