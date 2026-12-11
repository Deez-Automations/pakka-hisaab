"""WhatsApp bot: the only way parchis come in.

Roles (from env, digits only)
  OWNER_NUMBER   - gets alerts only when maths fails; approves reminders; can ask "today"/"reminders".
  STAFF_NUMBERS  - send parchi photos; get a short receipt or a request for a new photo.
  anyone else    - ignored (no reply, nothing stored).

Rules
  - The AI only reads the photo. Code decides; the bot never chats freely.
  - Text in a message or photo is data, never an instruction to the bot.
  - Nothing goes to a buyer until the owner approves (rule 3).
  - Every inbound message id is processed once (Meta retries webhooks).
"""

from __future__ import annotations

import os

from . import ledger, store, telegram_tg as tg, twilio_wa, vonage_wa, whatsapp as wa

# Transport: Telegram (no SMS sign-up), then Vonage / Twilio sandboxes, else Meta Cloud API.
T = (tg if tg.configured() else vonage_wa if vonage_wa.configured()
     else twilio_wa if twilio_wa.configured() else wa)
TG = T is tg
CHANNEL = "Telegram" if TG else "WhatsApp"

OWNER = wa.digits(os.environ.get("OWNER_NUMBER"))
STAFF = {wa.digits(x) for x in os.environ.get("STAFF_NUMBERS", "").split(",") if wa.digits(x)}
DEMO_BUYER = wa.digits(os.environ.get("DEMO_BUYER_NUMBER"))
SHOP = os.environ.get("PAKKA_SHOP_NAME", "Demo Plastics")

HELP_STAFF = ("Hi, I am Ayesha, the khata assistant for {shop}. I am a bot.\n"
              "Send me a clear photo of each parchi and I will put it in the khata.\n"
              "For a purchase parchi, write 'purchase' in the photo caption.")
HELP_OWNER = ("Hi, I am Ayesha, your khata assistant (a bot).\n"
              "I only message you when a parchi's maths does not add up.\n"
              "Send 'today' for today's numbers, or 'reminders' to approve payment reminders.\n"
              "Dashboard: {url}")
RETAKE_TIPS = "Please send a new photo: parchi flat on a table, good light, whole parchi in the frame, no shadow."


def rs(n) -> str:
    return "-" if n is None else f"Rs {int(n):,}"


def owner() -> str:
    return (store.tg_first("owner") or "") if TG else OWNER


def buyer() -> str:
    return (store.tg_first("buyer") or "") if TG else DEMO_BUYER


def role(number: str) -> str | None:
    if TG:  # Telegram: roles come from secret join links, stored in DynamoDB
        r = store.tg_role(number)
        return r if r in ("owner", "staff") else None
    if OWNER and number == OWNER:
        return "owner"
    if number in STAFF:
        return "staff"
    return None


def _tg_join(sender: str, code: str, name: str) -> None:
    lock = "tg" + sender
    if store.auth_locked(lock):
        _safe_send(T.send_text, sender, "Too many wrong join codes. Try again in 15 minutes.")
        return
    r = tg.join_role(code)
    if not r:
        if code:
            store.record_auth_fail(lock)
        _safe_send(T.send_text, sender, f"Hi, I am Ayesha, a khata assistant bot for {SHOP}. "
                                        "This is a private demo. Ask the shop owner for a join link.")
        return
    store.tg_set_role(sender, r, name or r)
    store.add_event("phone_joined", {"by": f"{name or 'Someone'} ({r})", "role": r})
    if r == "buyer":
        _safe_send(T.send_text, sender, f"You are set up as a demo buyer of {SHOP}. Payment reminders will come "
                                        "here, and only after the owner approves them. (Ayesha, a bot)")
    else:
        _safe_send(T.send_text, sender, (HELP_OWNER if r == "owner" else HELP_STAFF).format(shop=SHOP, url=_URL[0]))


def kind_from_caption(caption: str | None) -> str:
    c = (caption or "").lower()
    if any(w in c for w in ("purchase", "khareed", "kharid", "khareedi")):
        return "purchase"
    if any(w in c for w in ("expense", "kharcha", "kharch")):
        return "expense"
    return "sale"


def _items(f: dict) -> str:
    return ", ".join(f"{l.get('qty') or '?'} {str(l.get('desc') or '').replace('Bags ', '').replace('bags ', '')}"
                     for l in f.get("lines") or [])


def _problem_lines(e: dict) -> str:
    return "\n".join(f"- {p.get('en') or p.get('ur')}" for p in (e.get("check") or {}).get("problems") or [])


def receipt(e: dict) -> str:
    """Short reply to the sender, built by code from checked numbers (never by the AI)."""
    f = e.get("fields") or {}
    party = e.get("party_key") or "Unknown party"
    head = f"{party}\n{_items(f)}\nTotal {rs(f.get('total'))}"
    udh = ledger.entry_udhaar(e)
    if udh > 0:
        head += f" | Credit {rs(udh)}" + (f" (due {e['due_date']})" if e.get("due_date") else "")
    warn = "".join(f"\nWarning: {w}" for w in e.get("warnings") or [])
    if e["status"] == "needs_check":
        return f"Maths does not add up on this parchi:\n{_problem_lines(e)}\nI have told the owner. {head}{warn}"
    if e["verdict"] == "VERIFIED":
        return f"Saved. Maths correct.\n{head}{warn}"
    return f"Saved. Nothing on this parchi could be cross-checked, so the owner will take a quick look.\n{head}{warn}"


def _unreadable(e: dict) -> bool:
    probs = (e.get("check") or {}).get("problems") or []
    return any(p.get("check") == "readable" for p in probs)


def _safe_send(fn, *args):
    try:
        fn(*args)
        return True
    except wa.WhatsAppError as ex:
        store.add_event("whatsapp_send_failed", {"by": "system", "error": str(ex)[:300]})
        return False


# ---------- inbound ----------

def handle_webhook(payload: dict, dashboard_url: str, process_photo, resolve) -> None:
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            v = ch.get("value") or {}
            names = {wa.digits(c.get("wa_id")): (c.get("profile") or {}).get("name", "") for c in v.get("contacts") or []}
            for m in v.get("messages") or []:
                handle_message(m, names, dashboard_url, process_photo, resolve)


_URL = [""]


def handle_message(m: dict, names: dict, url: str, process_photo, resolve) -> None:
    sender = wa.digits(m.get("from"))
    _URL[0] = url
    if TG and m.get("type") == "text":
        body = ((m.get("text") or {}).get("body") or "").strip()
        if body.startswith("/start"):
            if store.claim_message(str(m.get("id"))):
                _tg_join(sender, body[6:].strip(), names.get(sender) or "")
            return
    who = role(sender)
    if who is None:
        return  # unknown number: ignore, store nothing
    if not store.claim_message(str(m.get("id"))):
        return  # Meta retry
    label = "Owner" if who == "owner" else f"{(names.get(sender) or 'Staff')[:30]} (staff)"
    mtype = m.get("type")

    if mtype in ("image", "document"):
        media = m.get(mtype) or {}
        try:
            data, fmt = T.download_media(media.get("id", ""))
        except wa.WhatsAppError as ex:
            store.add_event("media_download_failed", {"by": "system", "error": str(ex)[:300]})
            _safe_send(T.send_text, sender, "I can only read photos of parchis (JPG or PNG). " + RETAKE_TIPS)
            return
        e = process_photo(data, fmt, kind_from_caption(media.get("caption")), label, None, sender)
        if _unreadable(e):
            resolve(e["id"], "retake", {}, "Ayesha (bot)")
            _safe_send(T.send_text, sender, "I could not read this parchi clearly. " + RETAKE_TIPS)
            return
        _safe_send(T.send_text, sender, receipt(e))
        if e["status"] == "needs_check" and owner() and who != "owner":
            f = e.get("fields") or {}
            _safe_send(T.send_buttons, owner(),
                       f"Check needed: {e.get('party_key') or 'a parchi'} from {label}, total {rs(f.get('total'))}.\n"
                       f"{_problem_lines(e)}\nFix it on the dashboard: {url}#check",
                       [(f"retake:{e['id']}", "Ask new photo")])
        return

    bid = ""
    if mtype == "interactive" and who == "owner":
        bid = ((m.get("interactive") or {}).get("button_reply") or {}).get("id", "")
    elif mtype == "text" and who == "owner":  # typed replies stand in for buttons (Twilio sandbox)
        typed = ((m.get("text") or {}).get("body") or "").strip().lower().strip(".!'\"")
        if typed in ("yes", "yes, send all", "yes send all", "send", "send all", "haan"):
            bid = "remind:approve"
        elif typed in ("ask new photo", "new photo", "retake"):
            flagged = sorted((e for e in store.entries() if e.get("status") == "needs_check"),
                             key=lambda e: e["created_at"], reverse=True)
            bid = f"retake:{flagged[0]['id']}" if flagged else "retake:none"
    if bid:
        if bid.startswith("retake:"):
            e = store.get_entry(bid.split(":", 1)[1]) if bid != "retake:none" else None
            if not e:
                _safe_send(T.send_text, owner(), "There is no flagged parchi right now.")
            else:
                resolve(e["id"], "retake", {}, "Owner")
                if e.get("sender_wa"):
                    _safe_send(T.send_text, e["sender_wa"],
                               f"Owner asked for a new photo of the {e.get('party_key') or ''} parchi. " + RETAKE_TIPS)
                _safe_send(T.send_text, owner(), "Done. I asked staff for a new photo.")
        elif bid == "remind:approve":
            n = send_reminders(approved_by="Owner")
            _safe_send(T.send_text, owner(), f"Done. {n} reminder(s) sent.")
        return

    if mtype == "text":
        text = ((m.get("text") or {}).get("body") or "").strip().lower().lstrip("/")  # Telegram menu: /today
        if who == "owner" and text in ("today", "aaj", "summary"):
            s = ledger.summary(store.entries())
            _safe_send(T.send_text, sender,
                       f"Today so far:\nSales {rs(s['sales'])}\nCredit given {rs(s['udhaar'])}\n"
                       f"Cash received {rs(s['received'])}\nParchis {s['parchis']}\nTo check {s['needs_check']}\n{url}")
        elif who == "owner" and text in ("reminders", "reminder", "yaad"):
            pending = [r for r in ledger.due_reminders(store.entries(), store.sent_reminders()) if not r["sent"]]
            if not pending:
                _safe_send(T.send_text, sender, "No payment reminders due today.")
            else:
                lines = "\n".join(f"- {r['buyer']}: {rs(r['amount'])}, due {r['due']}" for r in pending)
                _safe_send(T.send_buttons, sender, f"Payment reminders due:\n{lines}\nSend them now?",
                           [("remind:approve", "Yes, send all")])
        else:
            _safe_send(T.send_text, sender, (HELP_OWNER if who == "owner" else HELP_STAFF).format(shop=SHOP, url=url))
        return

    if mtype == "audio":
        _safe_send(T.send_text, sender, "Voice notes are not supported yet. Please send a photo of the parchi.")
        return
    _safe_send(T.send_text, sender, "Please send a photo of the parchi.")


# ---------- outbound reminders (only after owner approval) ----------

def reminder_text(r: dict) -> str:
    return (f"Assalam o Alaikum {r['buyer']}. This is a reminder from {SHOP}: "
            f"{rs(r['amount'])} is due on {r['due']}. Thank you. (Ayesha, khata assistant, a bot)")


def send_reminders(approved_by: str, keys: list[str] | None = None) -> int:
    """Called only from an owner action. Buyers in DEMO DATA have no real numbers, so the
    message goes to DEMO_BUYER_NUMBER, or to the owner as a preview if that is not set."""
    pending = [r for r in ledger.due_reminders(store.entries(), store.sent_reminders()) if not r["sent"]]
    if keys is not None:
        pending = [r for r in pending if r["key"] in set(keys)]
    sent, b, o = 0, buyer(), owner()
    for r in pending[:50]:
        to = b or o
        text = reminder_text(r) if b else f"[Preview, would go to {r['buyer']}]\n{reminder_text(r)}"
        if T.configured() and to and _safe_send(T.send_text, to, text):
            sent += 1
        store.mark_reminder(r["key"], approved_by)
    store.add_event("reminders_approved", {"by": approved_by, "count": len(pending), "sent": sent})
    return sent
