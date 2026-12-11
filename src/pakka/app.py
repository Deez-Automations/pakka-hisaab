"""Lambda entry point (Function URL): dashboard page + JSON API.

Routes
  GET  /                      dashboard HTML (asks for the owner PIN in-browser)
  GET  /api/state             everything the dashboard shows
  POST /api/resolve           owner fixes a flagged parchi (re-checked by code)
  POST /api/reminders/approve owner approves the morning reminder batch (rule 3)
  GET  /api/khata.csv         end-of-day khata for accounting software (PIN in header only)
  GET  /webhook               Meta's verify handshake (verify token)
  POST /webhook               WhatsApp messages via Meta (signature-checked, then processed async)
  POST /twilio                WhatsApp messages via Twilio sandbox (signature-checked, async)
  POST /vonage/<token>        WhatsApp messages via Vonage sandbox (secret path + signed JWT if sent, async)
  POST /telegram              Telegram bot updates (secret-token header, async)

Parchi photos arrive ONLY through WhatsApp (webhook). The dashboard is where the owner looks,
fixes flagged parchis and approves reminders. DEMO DATA is loaded with deploy/seed_demo.py.

Security: every /api route needs the owner PIN (compared by hash, constant time).
The AI only reads; code decides status. Photos are private (short-lived links).
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import hmac
import json
import os
import re
import urllib.parse
from datetime import timedelta
from pathlib import Path

from . import bot, ledger, store, telegram_tg as tg, twilio_wa as tw, vonage_wa as vg, whatsapp as wa
from .checks import FAILED, UNVERIFIABLE, VERIFIED, check_parchi
from .reader import read_with_ladder

TOKEN_SHA256 = os.environ.get("PAKKA_TOKEN_SHA256", "")
DEMO_BIZ = os.environ.get("PAKKA_BIZ", "demo")
MAX_BODY = 5_000_000
HTML = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8")


def _resp(status: int, body, ctype="application/json", extra=None):
    h = {"content-type": ctype, "cache-control": "no-store", "x-content-type-options": "nosniff",
         "referrer-policy": "no-referrer"}
    h.update(extra or {})
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return {"statusCode": status, "headers": h, "body": body}


_ROLE = ["none"]  # dashboard role of the current request (set by _auth)


def _auth(event) -> int:
    """200 ok (and switches to that business), 401 wrong PIN, 429 locked out after too many wrong PINs.

    Each business has its own PIN. The demo business's PIN hash is in the Lambda env; every other
    business's PIN is stored salted + PBKDF2 in the GLOBAL registry (created by the bot at /start)."""
    ip = event.get("requestContext", {}).get("http", {}).get("sourceIp", "unknown")
    if store.auth_locked(ip):
        return 429
    h = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    tok = h.get("x-pakka-token") or ""  # header only: a PIN in a URL leaks into history and logs
    biz = (h.get("x-pakka-biz") or DEMO_BIZ).strip()
    if not re.fullmatch(r"[a-z0-9]{1,20}", biz):
        return 401
    b = store.business(biz)
    role = None
    if b and b.get("pin"):  # any business whose PIN was issued by the bot (the demo one too, once asked)
        if hmac.compare_digest(store.pin_hash(tok, b["salt"]), b["pin"]):
            role = "owner"
    elif biz == DEMO_BIZ:  # demo PIN from deploy, until the owner asks the bot for a new one
        if TOKEN_SHA256 and hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), TOKEN_SHA256):
            role = "owner"
    if role is None and b and b.get("staff_pin") and hmac.compare_digest(
            store.pin_hash(tok, b["staff_salt"]), b["staff_pin"]):
        role = "staff"
    if role:
        bot._use_business(biz)
        _ROLE[0] = role
        return 200
    if tok:
        store.record_auth_fail(ip)
    return 401


def _body(event) -> dict:
    raw = event.get("body") or ""
    if len(raw) > MAX_BODY * 1.4:
        raise ValueError("request too large")
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    return json.loads(raw or "{}")


# ---------- pipeline ----------

def _match_party(name: str | None, known: list[str]) -> tuple[str | None, bool]:
    """Map a read name onto a known party. Handwritten names (esp. Urdu) are
    unreliable, so a new name is booked but marked for a glance."""
    if not name:
        return None, False
    hit = difflib.get_close_matches(name.strip().upper(), [k.upper() for k in known], n=1, cutoff=0.8)
    if hit:
        return next(k for k in known if k.upper() == hit[0]), True
    return name.strip(), False


def _verdict_payload(v) -> dict:
    return {"status": v.status, "passed": v.checks_passed,
            "problems": [{"check": f.check, "field": f.field, "en": f.detail, "ur": f.ur} for f in v.failures]}


def process_photo(data: bytes, fmt: str, kind: str, sender: str, msg_id: str | None = None,
                  sender_wa: str | None = None) -> dict:
    if msg_id and not store.claim_message(msg_id):
        return {"duplicate": True}
    eid = store.new_id()
    photo_key = store.put_photo(eid, data, fmt)
    res = read_with_ladder(data, fmt)
    f, v = res["fields"], res["verdict"]
    all_entries = store.entries()
    known = sorted({e.get("party_key") for e in all_entries if e.get("party_key")})
    party, known_party = _match_party(f.get("party"), known)
    created = store.now_iso()
    e = {
        "id": eid, "created_at": created, "kind": kind, "sent_by": sender, "photo": photo_key,
        "via": bot.CHANNEL if sender_wa else "dashboard", "sender_wa": sender_wa,
        "fields": f, "original": f, "party_key": party, "known_party": known_party,
        "verdict": v.status, "check": _verdict_payload(v), "disagree": res["disagree"],
        "models": [r.get("model", "") for r in res["reads"]], "reads": len(res["reads"]),
        "warnings": [],
    }
    if not known_party and party:
        e["warnings"].append(f"New party name: '{party}'. Is it correct?")
    if kind == "sale":
        e["warnings"] += ledger.oversell(f.get("lines") or [], ledger.stock(all_entries, store.opening_stock()))
    e["status"] = "needs_check" if v.status == FAILED else "booked"
    tmp = {**e}
    if ledger.entry_udhaar(tmp) > 0:
        e["due_date"] = (ledger.now_pkt().date() + timedelta(days=ledger.DEFAULT_TERMS_DAYS)).isoformat()
    store.save_entry(e)
    store.add_event("parchi_received", {"entry": eid, "by": sender, "verdict": v.status, "reads": e["reads"],
                                        "party": party})
    return e


def book_told(fields: dict, kind: str, sender: str, sender_wa: str, via: str) -> dict:
    """An entry the sender TOLD Ayesha (voice or text), read back by code and confirmed by them.
    No paper to cross-check, so it is UNVERIFIABLE: booked, with a quick look for the owner."""
    all_entries = store.entries()
    known = sorted({e.get("party_key") for e in all_entries if e.get("party_key")})
    party, known_party = _match_party(fields.get("party"), known)
    e = {"id": store.new_id(), "created_at": store.now_iso(), "kind": kind, "sent_by": sender, "photo": None,
         "via": via, "sender_wa": sender_wa, "fields": fields, "original": fields, "party_key": party,
         "known_party": known_party, "verdict": UNVERIFIABLE,
         "check": {"status": UNVERIFIABLE, "passed": 0, "problems": []}, "disagree": [], "models": [], "reads": 0,
         "warnings": [], "status": "booked", "told": True}
    if not known_party and party:
        e["warnings"].append(f"New party name: '{party}'. Is it correct?")
    if kind == "sale":
        e["warnings"] += ledger.oversell(fields.get("lines") or [], ledger.stock(all_entries, store.opening_stock()))
        if ledger.entry_udhaar(e) > 0:
            e["due_date"] = (ledger.now_pkt().date() + timedelta(days=ledger.DEFAULT_TERMS_DAYS)).isoformat()
    store.save_entry(e)
    store.add_event("entry_told", {"entry": e["id"], "by": sender, "kind": kind, "party": party, "via": via})
    return e


def resolve(entry_id: str, action: str, patch: dict, by: str) -> dict:
    e = store.get_entry(entry_id)
    if not e:
        raise KeyError(entry_id)
    if action == "retake":
        e["status"] = "retake_requested"
        store.save_entry(e)
        store.add_event("retake_requested", {"entry": entry_id, "by": by})
        return e
    fields = json.loads(json.dumps(e["fields"]))
    for k in ("total", "balance", "party", "bill_no"):
        if k in patch:
            fields[k] = patch[k]
    for i, ln in enumerate(patch.get("lines") or []):
        if i < len(fields.get("lines") or []):
            fields["lines"][i].update({k: v for k, v in ln.items() if k in ("qty", "rate", "amount")})
    v = check_parchi(fields)
    before = e["check"]
    e["fields"], e["verdict"], e["check"] = fields, v.status, _verdict_payload(v)
    if patch.get("party"):
        e["party_key"], e["known_party"] = patch["party"], True
    e["status"] = "resolved" if v.status != FAILED else "needs_check"
    store.save_entry(e)
    store.add_event("owner_corrected", {"entry": entry_id, "by": by, "patch": patch,
                                         "was": before["status"], "now": v.status})
    return e


# ---------- views ----------

def state(role: str = "owner") -> dict:
    es = store.entries()
    if role == "staff":  # staff PIN: the records only; no totals, balances, stock, reminders or activity
        out = []
        for e in sorted(es, key=lambda x: x["created_at"], reverse=True)[:60]:
            x = {k: e[k] for k in e if k not in ("original", "sender_wa")}
            x["udhaar"] = ledger.entry_udhaar(e)
            x["photo_url"] = store.photo_url(e["photo"]) if e.get("photo") else None
            out.append(x)
        return {"role": "staff", "demo": store.BIZ == DEMO_BIZ, "channel": bot.CHANNEL,
                "shop": bot._CTX["shop"] if store.BIZ != DEMO_BIZ else "Demo Plastics, Ravi Road",
                "now": ledger.now_pkt().isoformat(timespec="minutes"), "entries": out,
                "summary": {"sales": 0, "udhaar": 0, "received": 0, "parchis": 0, "needs_check": 0},
                "buyers": [], "stock": [], "reminders": [], "events": []}
    plans = store.reminder_plans()
    st = ledger.stock(es, store.opening_stock())
    out_entries = []
    for e in sorted(es, key=lambda x: x["created_at"], reverse=True)[:60]:
        x = {k: e[k] for k in e if k not in ("original", "sender_wa")}  # phone numbers stay server-side
        x["udhaar"] = ledger.entry_udhaar(e)
        x["photo_url"] = store.photo_url(e["photo"]) if e.get("photo") else None
        out_entries.append(x)
    return {
        "role": "owner",
        "demo": store.BIZ == DEMO_BIZ,
        "shop": bot._CTX["shop"] if store.BIZ != DEMO_BIZ else "Demo Plastics, Ravi Road",
        "channel": bot.CHANNEL,
        "now": ledger.now_pkt().isoformat(timespec="minutes"),
        "summary": ledger.summary(es),
        "entries": out_entries,
        "buyers": [{**b, "remind_on": ledger.remind_on(b.get("next_due"), plans.get(b["name"], ledger.DEFAULT_REMIND_DAYS))
                    if b["balance"] > 0 else None} for b in ledger.buyers(es)],
        "stock": st,
        "reminders": ledger.due_reminders(es, store.sent_reminders(), plans=store.reminder_plans()),
        "events": store.events(30),
    }


DEMO_STOCK = {"PPCO": 40, "Crystal": 22, "HDPE": 8, "LDPE": 30, "PP Raffia": 15}


def seed() -> dict:
    """Labelled DEMO DATA: older credit, today's sales, a purchase, and one parchi with a maths error."""
    for k, v in DEMO_STOCK.items():
        store.set_opening_stock(k, v)
    now = ledger.now_pkt()
    # (party, lines[(desc, qty, rate, written_amount or None)], paid, days_ago, hour_or_hours_ago, sender, kind)
    samples = [
        ("Al-Noor Plastic (DEMO)", [("Bags LDPE", 6, 15400, None), ("Bags HDPE", 2, 17100, None)], 50000, 16, 11, "Bilal (demo staff)", "sale"),
        ("Rehman Polymers (DEMO)", [("Bags Crystal", 4, 16200, None)], 30000, 14, 15, "Asif (demo staff)", "sale"),
        ("Demo Traders (DEMO)", [("Bags PPCO with UV", 5, 18500, None)], 0, 3, 12, "Bilal (demo staff)", "sale"),
        ("Demo Petrochem Supplier (DEMO)", [("Bags PPCO", 20, 17900, None)], 358000, 2, 10, "Owner", "purchase"),
        ("Madina Packages (DEMO)", [("Bags LDPE", 3, 15400, None)], 46200, 0, 5, "Bilal (demo staff)", "sale"),
        ("Demo Traders (DEMO)", [("Bags PPCO with UV", 4, 18500, None)], 20000, 0, 3, "Asif (demo staff)", "sale"),
        ("Bismillah Plastic (DEMO)", [("Bags PPCO", 10, 18500, None), ("Bags Crystal", 6, 16200, 96200)], 100000, 0, 1, "Bilal (demo staff)", "sale"),
    ]
    for n, (party, lines, paid, days, hour, by, kind) in enumerate(samples):
        ls = [{"desc": d, "qty": q, "unit": "bag", "rate": r, "amount": w if w is not None else q * r}
              for d, q, r, w in lines]
        total = sum(x["amount"] for x in ls)
        f = {"doc_type": "bill", "bill_no": f"D{601 + n}", "party": party, "lines": ls, "total": total,
             "total_in_words": None, "payments": [{"method": "cash", "amount": paid}] if paid else [],
             "balance": total - paid, "signed": True, "unclear": []}
        v = check_parchi(f)
        if days:
            at = (now - timedelta(days=days)).replace(hour=hour, minute=10, second=0, microsecond=0)
        else:
            at = now - timedelta(hours=hour)
        e = {"id": store.new_id(), "created_at": at.isoformat(timespec="seconds"), "kind": kind,
             "sent_by": by, "via": bot.CHANNEL, "photo": None, "fields": f, "original": f, "party_key": party,
             "known_party": True, "verdict": v.status, "check": _verdict_payload(v), "disagree": [], "models": [],
             "reads": 1, "warnings": [], "status": "needs_check" if v.status == "FAILED" else "booked",
             "demo_seed": True,
             "due_date": (at.date() + timedelta(days=ledger.DEFAULT_TERMS_DAYS)).isoformat()
             if kind == "sale" and total > paid else None}
        store.save_entry(e)
        store.add_event("parchi_received", {"by": by, "verdict": v.status, "party": party,
                                            "at_override": e["created_at"]})
    store.add_event("demo_seeded", {"by": "system", "note": "DEMO DATA loaded"})
    return {"ok": True}


# ---------- router ----------

def _raw(event) -> bytes:
    raw = event.get("body") or ""
    if len(raw) > MAX_BODY:
        raise ValueError("request too large")
    return base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode("utf-8")


def _dashboard_url(event) -> str:
    return "https://" + event.get("requestContext", {}).get("domainName", "") + "/"


def _async(job: dict) -> None:
    """Acknowledge the webhook at once; the AI read happens in a separate invocation of this function."""
    import boto3
    boto3.client("lambda").invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
                                  Payload=json.dumps(job).encode())


def handler(event, context):
    store.set_biz(DEMO_BIZ)  # warm containers: never carry one business into the next request
    _ROLE[0] = "none"  # set only by a successful _auth
    bot._CTX["shop"] = bot.SHOP
    # async job (only reachable by this function invoking itself; URL events always carry requestContext.http)
    if "requestContext" not in event and event.get("pakka_job") == "wa_inbound":
        bot.handle_webhook(event["payload"], event.get("url", ""), process_photo, resolve)
        return {"ok": True}
    if "requestContext" not in event and event.get("pakka_job") in ("tw_inbound", "vg_inbound", "tg_inbound"):
        bot.handle_message(event["message"], event.get("names") or {}, event.get("url", ""), process_photo, resolve)
        return {"ok": True}
    if "requestContext" not in event and event.get("pakka_job") == "voice_selftest":  # IAM-only direct invoke
        from . import voice
        wav, secs = voice.ogg_to_wav(base64.b64decode(event["audio_b64"]))
        heard = voice.transcribe(wav, "wav")
        mp3 = voice.speak("Ji, " + heard[:200])
        return {"seconds": round(secs, 1), "wav_bytes": len(wav), "heard": heard, "reply_mp3_bytes": len(mp3)}
    if "requestContext" not in event and event.get("pakka_job") == "morning":  # EventBridge, 9:00 PKT daily
        return {"owners_asked": bot.morning()}
    if "requestContext" not in event and event.get("pakka_job") == "el_samples":  # IAM-only: send to demo owner
        from . import voice
        to = store.tg_first("owner", DEMO_BIZ)
        out = []
        for vid, label, text in event.get("samples", []):
            try:
                tg.send_voice(to, voice.eleven(text, vid), f"ElevenLabs sample: {label}")
                out.append([label, "ok"])
            except Exception as ex:
                out.append([label, str(ex)[:200]])
        return {"results": out}
    if "requestContext" not in event and event.get("pakka_job") == "voice_samples":  # IAM-only: send to demo owner
        from . import voice
        to = store.tg_first("owner", DEMO_BIZ)
        line = event.get("text", "")
        for vid, eng in event.get("voices", []):
            tg.send_voice(to, voice.speak(line, vid, eng), f"Voice sample: {vid} ({eng})")
        return {"sent": len(event.get("voices", []))}
    if "requestContext" not in event and event.get("pakka_job") == "tg_setup":  # IAM-only direct invoke
        try:
            return tg.setup(event["url"])
        except wa.WhatsAppError as ex:
            return {"error": str(ex)[:300]}
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    try:
        if path == "/webhook" and method == "GET":
            ch = wa.verify_challenge(event.get("queryStringParameters") or {})
            return _resp(200, ch, "text/plain") if ch is not None else _resp(403, {"error": "forbidden"})
        if path == "/twilio" and method == "POST":
            params = dict(urllib.parse.parse_qsl(_raw(event).decode("utf-8"), keep_blank_values=True))
            sig = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("x-twilio-signature")
            if not tw.valid_signature(_dashboard_url(event) + "twilio", params, sig):
                return _resp(401, {"error": "bad signature"})
            msg = tw.to_message(params)
            _async({"pakka_job": "tw_inbound", "message": msg, "url": _dashboard_url(event),
                    "names": {msg["from"]: params.get("ProfileName", "")[:40]}})
            return _resp(200, '<?xml version="1.0" encoding="UTF-8"?><Response></Response>', "text/xml")
        if path == "/telegram" and method == "POST":
            sec = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("x-telegram-bot-api-secret-token")
            if not tg.valid_secret(sec):
                return _resp(401, {"error": "bad secret"})
            msg, names, cq = tg.to_message(json.loads(_raw(event) or b"{}"))
            if cq:
                tg.answer_callback(cq)
            if msg and msg["from"]:
                _async({"pakka_job": "tg_inbound", "message": msg, "url": _dashboard_url(event), "names": names})
            return _resp(200, {"ok": True})
        if path.startswith("/vonage/") and method == "POST":
            if not vg.path_ok(path):
                return _resp(404, {"error": "not found"})
            raw = _raw(event)
            authz = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("authorization")
            if authz and not vg.valid_jwt(authz, raw):
                return _resp(401, {"error": "bad signature"})
            if path.rstrip("/").endswith("/status"):
                return _resp(200, {"ok": True})
            msg, names = vg.to_message(json.loads(raw or b"{}"))
            if msg["from"] and msg["id"] != "vg-":
                _async({"pakka_job": "vg_inbound", "message": msg, "url": _dashboard_url(event), "names": names})
            return _resp(200, {"ok": True})
        if path == "/webhook" and method == "POST":
            raw = _raw(event)
            sig = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("x-hub-signature-256")
            if not wa.valid_signature(raw, sig):
                return _resp(401, {"error": "bad signature"})
            payload = json.loads(raw or b"{}")
            if any(ch.get("value", {}).get("messages") for en in payload.get("entry") or [] for ch in en.get("changes") or []):
                _async({"pakka_job": "wa_inbound", "payload": payload, "url": _dashboard_url(event)})
            return _resp(200, {"ok": True})
        if method == "GET" and path in ("/", "/index.html"):
            return _resp(200, HTML, "text/html; charset=utf-8",
                         {"content-security-policy": "default-src 'self'; img-src 'self' https://*.amazonaws.com data:; "
                          "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
                          "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})
        if not path.startswith("/api/"):
            return _resp(404, {"error": "not found"})
        auth = _auth(event)
        if auth == 429:
            return _resp(429, {"error": "Too many wrong PINs. Try again in 15 minutes."})
        if auth != 200:
            return _resp(401, {"error": "Wrong PIN"})
        if method == "GET" and path == "/api/state":
            return _resp(200, state(_ROLE[0]))
        if _ROLE[0] != "owner":  # everything below changes money or shows owner data
            return _resp(403, {"error": "Owner only"})
        if method == "GET" and path == "/api/khata.csv":
            return _resp(200, ledger.khata_csv(store.entries()), "text/csv; charset=utf-8",
                         {"content-disposition": "attachment; filename=pakka-khata-DEMO.csv"})
        if method == "POST" and path == "/api/resolve":
            b = _body(event)
            return _resp(200, resolve(b["id"], b.get("action", "accept"), b.get("patch") or {}, "Owner"))
        if method == "POST" and path == "/api/reminders/approve":
            keys = [str(k) for k in (_body(event).get("keys") or [])][:50]
            sent = bot.send_reminders(approved_by="Owner (dashboard)", keys=keys)
            return _resp(200, {"approved": len(keys), "sent": sent if bot.T.configured() else None})
        return _resp(404, {"error": "not found"})
    except (KeyError, ValueError) as ex:
        return _resp(400, {"error": str(ex)[:200]})
