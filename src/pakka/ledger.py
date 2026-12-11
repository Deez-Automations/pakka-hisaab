"""Turns stored entries into what the owner sees: today's totals, the
check-queue, buyer balances, stock, due reminders and the CSV khata.

Pure functions over plain dicts so they can be unit-tested without AWS.
All money is int rupees.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta, timezone

from .checks import _int

PKT = timezone(timedelta(hours=5))  # Pakistan time, no DST

# DEMO catalog: plastic granules sold in 25 kg bags. Matching is by keyword.
CATALOG = {
    "PPCO": ("ppco",),
    "Crystal": ("crystal", "gpps"),
    "HDPE": ("hdpe",),
    "LDPE": ("ldpe",),
    "PP Raffia": ("raffia",),
}
LOW_STOCK_BAGS = 10
DEFAULT_TERMS_DAYS = 15


def item_key(desc: str | None) -> str:
    d = (desc or "").lower()
    for key, words in CATALOG.items():
        if any(w in d for w in words):
            return key
    return "Other"


def now_pkt() -> datetime:
    return datetime.now(PKT)


def entry_udhaar(e: dict) -> int:
    """Credit left on this entry: total minus everything paid."""
    f = e["fields"]
    total = _int(f.get("total")) or 0
    paid = sum(_int(p.get("amount")) or 0 for p in f.get("payments") or [])
    bal = _int(f.get("balance"))
    return bal if bal is not None else max(total - paid, 0)


def is_booked(e: dict) -> bool:
    return e.get("status") in ("booked", "resolved")


def summary(entries: list[dict], today: date | None = None) -> dict:
    today = today or now_pkt().date()
    s = {"sales": 0, "udhaar": 0, "received": 0, "parchis": 0, "needs_check": 0}
    for e in entries:
        if e.get("status") == "needs_check":
            s["needs_check"] += 1
        if not is_booked(e) or e.get("kind") not in ("sale", "payment"):
            continue
        if datetime.fromisoformat(e["created_at"]).astimezone(PKT).date() != today:
            continue
        f = e["fields"]
        if e.get("kind") == "payment":  # money received against older credit
            s["received"] += sum(_int(p.get("amount")) or 0 for p in f.get("payments") or [])
            continue
        s["parchis"] += 1
        s["sales"] += _int(f.get("total")) or 0
        s["received"] += sum(_int(p.get("amount")) or 0 for p in f.get("payments") or [])
        s["udhaar"] += entry_udhaar(e)
    return s


def buyers(entries: list[dict], today: date | None = None) -> list[dict]:
    today = today or now_pkt().date()
    out: dict[str, dict] = {}
    for e in sorted(entries, key=lambda x: x["created_at"]):
        if not is_booked(e) or e.get("kind") not in ("sale", "payment"):
            continue
        name = e.get("party_key") or e["fields"].get("party") or "Unknown"
        b = out.setdefault(name, {"name": name, "balance": 0, "entries": [], "next_due": None, "overdue": False})
        u = entry_udhaar(e)
        b["balance"] += u
        b["entries"].append({"id": e["id"], "at": e["created_at"], "total": _int(e["fields"].get("total")),
                             "udhaar": u, "due": e.get("due_date"), "verdict": e.get("verdict")})
        if u > 0 and e.get("due_date"):
            d = date.fromisoformat(e["due_date"])
            if b["next_due"] is None or d < date.fromisoformat(b["next_due"]):
                b["next_due"] = d.isoformat()
            if d < today:
                b["overdue"] = True
    return sorted(out.values(), key=lambda b: (-b["overdue"], -b["balance"]))


def stock(entries: list[dict], opening: dict[str, int]) -> list[dict]:
    """Bags on hand per item = opening + purchases - sales (booked only)."""
    qty = dict(opening)
    sold7: dict[str, int] = {}
    week_ago = now_pkt() - timedelta(days=7)
    for e in entries:
        if not is_booked(e):
            continue
        sign = -1 if e.get("kind") == "sale" else 1
        for ln in e["fields"].get("lines") or []:
            q = _int(ln.get("qty"))
            if q is None:
                continue
            k = item_key(ln.get("desc"))
            qty[k] = qty.get(k, 0) + sign * q
            if sign < 0 and datetime.fromisoformat(e["created_at"]) >= week_ago:
                sold7[k] = sold7.get(k, 0) + q
    rows = []
    for k, q in sorted(qty.items()):
        per_day = sold7.get(k, 0) / 7
        rows.append({"item": k, "bags": q, "low": q <= LOW_STOCK_BAGS,
                     "days_left": round(q / per_day, 1) if per_day else None})
    return rows


def oversell(lines: list[dict], stock_rows: list[dict]) -> list[str]:
    """Warnings for a NEW sale that asks for more bags than we have."""
    have = {r["item"]: r["bags"] for r in stock_rows}
    need: dict[str, int] = {}
    for ln in lines or []:
        q = _int(ln.get("qty"))
        if q:
            k = item_key(ln.get("desc"))
            need[k] = need.get(k, 0) + q
    return [f"{k}: order needs {n} bags, stock has only {have.get(k, 0)}" for k, n in need.items()
            if k != "Other" and n > have.get(k, 0)]


DEFAULT_REMIND_DAYS = 2  # remind this many days before the due date unless the owner set another for a buyer


def remind_on(due_iso: str | None, days_before: int) -> str | None:
    """The day a buyer's reminder is due to go out. Due dates themselves never change here."""
    if not due_iso:
        return None
    return (date.fromisoformat(due_iso) - timedelta(days=days_before)).isoformat()


def due_reminders(entries: list[dict], sent: set[str], today: date | None = None,
                  plans: dict[str, int] | None = None) -> list[dict]:
    """Buyers whose reminder day has come (their own timing, default 2 days before due) or who are overdue,
    not yet reminded today."""
    today = today or now_pkt().date()
    out = []
    for b in buyers(entries, today):
        if b["balance"] <= 0 or not b["next_due"]:
            continue
        due = date.fromisoformat(b["next_due"])
        days = (due - today).days
        if days > (plans or {}).get(b["name"], DEFAULT_REMIND_DAYS):
            continue
        key = f"{today.isoformat()}#{b['name']}"
        when = "overdue" if days < 0 else ("aaj" if days == 0 else f"{days} din")
        out.append({"key": key, "buyer": b["name"], "amount": b["balance"], "due": b["next_due"],
                    "when": when, "sent": key in sent})
    return out


def khata_csv(entries: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["DEMO DATA", "", "", "", "", "", "", "", "", ""])
    w.writerow(["date_time_pkt", "kind", "bill_no", "party", "item", "bags", "rate", "amount",
                "parchi_total", "udhaar", "verdict", "sent_by"])
    for e in sorted(entries, key=lambda x: x["created_at"]):
        if not is_booked(e):
            continue
        f = e["fields"]
        t = datetime.fromisoformat(e["created_at"]).astimezone(PKT).strftime("%Y-%m-%d %H:%M")
        for ln in f.get("lines") or [{}]:
            w.writerow([t, e.get("kind"), f.get("bill_no"), e.get("party_key") or f.get("party"),
                        item_key(ln.get("desc")), ln.get("qty"), ln.get("rate"), ln.get("amount"),
                        f.get("total"), entry_udhaar(e), e.get("verdict"), e.get("sent_by")])
    return buf.getvalue()
