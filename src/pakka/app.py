"""Lambda entry point (Function URL): dashboard page + JSON API.

Routes
  GET  /                      dashboard HTML (asks for the owner PIN in-browser)
  GET  /api/state             everything the dashboard shows
  POST /api/upload            parchi photo -> read -> check -> book or flag
  POST /api/resolve           owner fixes a flagged parchi (re-checked by code)
  POST /api/reminders/approve owner approves the morning reminder batch (rule 3)
  GET  /api/khata.csv?t=PIN   end-of-day khata for accounting software
  POST /api/seed              load labelled DEMO DATA (opening stock + sample entries)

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
from datetime import timedelta
from pathlib import Path

from . import ledger, store
from .checks import FAILED, UNVERIFIABLE, VERIFIED, check_parchi
from .reader import read_with_ladder

TOKEN_SHA256 = os.environ.get("PAKKA_TOKEN_SHA256", "")
MAX_BODY = 5_000_000
HTML = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8")


def _resp(status: int, body, ctype="application/json", extra=None):
    h = {"content-type": ctype, "cache-control": "no-store", "x-content-type-options": "nosniff",
         "referrer-policy": "no-referrer"}
    h.update(extra or {})
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return {"statusCode": status, "headers": h, "body": body}


def _auth(event) -> int:
    """200 ok, 401 wrong PIN, 429 locked out after too many wrong PINs."""
    if not TOKEN_SHA256:
        return 401
    ip = event.get("requestContext", {}).get("http", {}).get("sourceIp", "unknown")
    if store.auth_locked(ip):
        return 429
    h = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    tok = h.get("x-pakka-token") or (event.get("queryStringParameters") or {}).get("t") or ""
    if hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), TOKEN_SHA256):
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


def process_photo(data: bytes, fmt: str, kind: str, sender: str, msg_id: str | None = None) -> dict:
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
        "fields": f, "original": f, "party_key": party, "known_party": known_party,
        "verdict": v.status, "check": _verdict_payload(v), "disagree": res["disagree"],
        "models": [r.get("model", "") for r in res["reads"]], "reads": len(res["reads"]),
        "warnings": [],
    }
    if not known_party and party:
        e["warnings"].append(f"Naya party naam: '{party}' - sahi hai?")
    if kind == "sale":
        e["warnings"] += ledger.oversell(f.get("lines") or [], ledger.stock(all_entries, store.opening_stock()))
    e["status"] = "needs_check" if v.status == FAILED else "booked"
    tmp = {**e}
    if ledger.entry_udhaar(tmp) > 0:
        e["due_date"] = (ledger.now_pkt().date() + timedelta(days=ledger.DEFAULT_TERMS_DAYS)).isoformat()
    store.save_entry(e)
    store.add_event("parchi_received", {"entry": eid, "by": sender, "verdict": v.status, "reads": e["reads"]})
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

def state() -> dict:
    es = store.entries()
    st = ledger.stock(es, store.opening_stock())
    out_entries = []
    for e in sorted(es, key=lambda x: x["created_at"], reverse=True)[:60]:
        x = {k: e[k] for k in e if k not in ("original",)}
        x["udhaar"] = ledger.entry_udhaar(e)
        x["photo_url"] = store.photo_url(e["photo"]) if e.get("photo") else None
        out_entries.append(x)
    return {
        "demo": True,
        "now": ledger.now_pkt().isoformat(timespec="minutes"),
        "summary": ledger.summary(es),
        "entries": out_entries,
        "buyers": ledger.buyers(es),
        "stock": st,
        "reminders": ledger.due_reminders(es, store.sent_reminders()),
        "events": store.events(30),
    }


DEMO_STOCK = {"PPCO": 40, "Crystal": 22, "HDPE": 8, "LDPE": 30, "PP Raffia": 15}


def seed() -> dict:
    for k, v in DEMO_STOCK.items():
        store.set_opening_stock(k, v)
    today = ledger.now_pkt()
    samples = [
        ("Demo Traders (DEMO)", [("Bags PPCO with UV", 5, 18500)], 0, -3, "Bilal (demo staff)"),
        ("Rehman Polymers (DEMO)", [("Bags Crystal", 4, 16200)], 30000, -14, "Asif (demo staff)"),
        ("Al-Noor Plastic (DEMO)", [("Bags LDPE", 6, 15400), ("Bags HDPE", 2, 17100)], 50000, -16, "Bilal (demo staff)"),
    ]
    for party, lines, paid, days, by in samples:
        ls = [{"desc": d, "qty": q, "unit": "bag", "rate": r, "amount": q * r} for d, q, r in lines]
        total = sum(l["amount"] for l in ls)
        f = {"doc_type": "bill", "bill_no": f"D{abs(days)}", "party": party, "lines": ls, "total": total,
             "total_in_words": None, "payments": [{"method": "cash", "amount": paid}] if paid else [],
             "balance": total - paid, "signed": True, "unclear": []}
        v = check_parchi(f)
        at = (today + timedelta(days=days)).astimezone(ledger.PKT)
        e = {"id": store.new_id(), "created_at": at.isoformat(timespec="seconds"), "kind": "sale",
             "sent_by": by, "photo": None, "fields": f, "original": f, "party_key": party, "known_party": True,
             "verdict": v.status, "check": _verdict_payload(v), "disagree": [], "models": [], "reads": 0,
             "warnings": [], "status": "booked", "demo_seed": True,
             "due_date": (at.date() + timedelta(days=ledger.DEFAULT_TERMS_DAYS)).isoformat() if total > paid else None}
        store.save_entry(e)
    store.add_event("demo_seeded", {"by": "system", "note": "DEMO DATA loaded"})
    return {"ok": True}


# ---------- router ----------

def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    try:
        if method == "GET" and path in ("/", "/index.html"):
            return _resp(200, HTML, "text/html; charset=utf-8",
                         {"content-security-policy": "default-src 'self'; img-src 'self' https://*.amazonaws.com data:; "
                          "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
                          "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})
        if not path.startswith("/api/"):
            return _resp(404, {"error": "not found"})
        auth = _auth(event)
        if auth == 429:
            return _resp(429, {"error": "Bohat ghalat PIN - 15 minute baad koshish karein / too many wrong PINs, try in 15 min"})
        if auth != 200:
            return _resp(401, {"error": "PIN galat hai / wrong PIN"})
        if method == "GET" and path == "/api/state":
            return _resp(200, state())
        if method == "GET" and path == "/api/khata.csv":
            return _resp(200, ledger.khata_csv(store.entries()), "text/csv; charset=utf-8",
                         {"content-disposition": "attachment; filename=pakka-khata-DEMO.csv"})
        if method == "POST" and path == "/api/upload":
            b = _body(event)
            fmt = b.get("fmt", "jpeg")
            if fmt not in ("jpeg", "png", "webp"):
                return _resp(400, {"error": "sirf photo (jpg/png)"})
            kind = b.get("kind") if b.get("kind") in ("sale", "purchase", "expense") else "sale"
            sender = str(b.get("sender") or "Owner (dashboard)")[:40]
            return _resp(200, process_photo(base64.b64decode(b["image_b64"]), fmt, kind, sender))
        if method == "POST" and path == "/api/resolve":
            b = _body(event)
            return _resp(200, resolve(b["id"], b.get("action", "accept"), b.get("patch") or {}, "Owner"))
        if method == "POST" and path == "/api/reminders/approve":
            keys = _body(event).get("keys") or []
            for k in keys[:50]:
                store.mark_reminder(str(k), "Owner")
            store.add_event("reminders_approved", {"by": "Owner", "count": len(keys)})
            return _resp(200, {"approved": len(keys), "whatsapp": "pending setup"})
        if method == "POST" and path == "/api/seed":
            return _resp(200, seed())
        return _resp(404, {"error": "not found"})
    except (KeyError, ValueError) as ex:
        return _resp(400, {"error": str(ex)[:200]})
