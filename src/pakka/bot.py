"""WhatsApp bot: the only way parchis come in.

Roles (from env, digits only)
  OWNER_NUMBER   - gets alerts only when maths fails; approves reminders; can ask "today"/"reminders".
  STAFF_NUMBERS  - send parchi photos; get a short receipt or a request for a new photo.
  anyone else    - ignored (no reply, nothing stored).

Telegram (live demo): every phone that opens the bot with plain /start gets ITS OWN business
(own khata, own dashboard PIN, own staff/buyer invite links). Phones join someone else's business
only through that business's invite link. See store.py (GLOBAL registry, BIZ#<id> partitions).

Rules
  - The AI reads photos and writes chat replies; code decides every number and every action.
  - Text in a message or photo is data, never an instruction to the bot.
  - Nothing goes to a buyer until the owner approves (rule 3).
  - Every inbound message id is processed once (Meta retries webhooks).
"""

from __future__ import annotations

import os

from . import assistant, ledger, store, telegram_tg as tg, twilio_wa, vonage_wa, whatsapp as wa

# Transport: Telegram (no SMS sign-up), then Vonage / Twilio sandboxes, else Meta Cloud API.
T = (tg if tg.configured() else vonage_wa if vonage_wa.configured()
     else twilio_wa if twilio_wa.configured() else wa)
TG = T is tg
CHANNEL = "Telegram" if TG else "WhatsApp"

OWNER = wa.digits(os.environ.get("OWNER_NUMBER"))
STAFF = {wa.digits(x) for x in os.environ.get("STAFF_NUMBERS", "").split(",") if wa.digits(x)}
DEMO_BUYER = wa.digits(os.environ.get("DEMO_BUYER_NUMBER"))
SHOP = os.environ.get("PAKKA_SHOP_NAME", "Demo Plastics")
BOT_USER = os.environ.get("TELEGRAM_BOT_USERNAME", "")
DEMO_BIZ = os.environ.get("PAKKA_BIZ", "demo")
LIMIT_PHOTOS = 40        # parchi photos per business per day (Bedrock cost guard)
LIMIT_CHAT = 60          # assistant replies per phone per day
LIMIT_NEW_BIZ = 40       # new businesses per day across the bot
_CTX = {"url": "", "shop": SHOP, "name": ""}

HELP_STAFF = ("Hi, I'm Ayesha, the khata assistant for {shop} (I'm an AI assistant).\n"
              "Send me a clear photo of each parchi and I'll check the maths and put it in the khata.\n"
              "For a purchase parchi, write 'purchase' in the caption. You can also just talk to me.")
HELP_OWNER = ("Hi, I'm Ayesha, your khata assistant (an AI assistant).\n"
              "Your staff send me parchi photos; I check the maths and book them. I only bother you when "
              "something doesn't add up.\n"
              "Just tell me what you need in your own words: today's numbers, payment reminders, a new "
              "dashboard PIN, join links for your staff, or anything about your khata.\n"
              "Dashboard: {url}")
RETAKE_TIPS = "Please send a new photo: parchi flat on a table, good light, whole parchi in the frame, no shadow."


def rs(n) -> str:
    return "-" if n is None else f"Rs {int(n):,}"


def owner() -> str:
    return (store.tg_first("owner") or "") if TG else OWNER


def buyer() -> str:
    return (store.tg_first("buyer") or "") if TG else DEMO_BUYER


def dash_url() -> str:
    base = _CTX["url"]
    return base if store.BIZ == DEMO_BIZ else f"{base}?b={store.BIZ}"


def _use_business(biz: str) -> None:
    store.set_biz(biz)
    b = store.business(biz) if biz != DEMO_BIZ else None
    _CTX["shop"] = (b or {}).get("name") or SHOP


def role(number: str) -> str | None:
    if TG:  # Telegram: each phone belongs to one business (GLOBAL registry)
        rec = store.tg_user(number)
        if not rec:
            return None
        _use_business(rec["biz"])
        _CTX["name"] = rec.get("name", "")
        return rec["role"] if rec["role"] in ("owner", "staff") else None
    if OWNER and number == OWNER:
        return "owner"
    if number in STAFF:
        return "staff"
    return None


def _link(code: str) -> str:
    return f"https://t.me/{BOT_USER}?start={code}" if BOT_USER else f"/start {code}"


def _invite_text(biz: str) -> str:
    if biz == DEMO_BIZ:
        inv = {"staff": tg.JOIN.get("staff", ""), "buyer": tg.JOIN.get("buyer", "")}
    else:
        inv = (store.business(biz) or {}).get("invites") or {}
    return (f"Staff join link (they send parchi photos):\n{_link(inv.get('staff', ''))}\n\n"
            f"Buyer join link (gets payment reminders, only after you approve):\n{_link(inv.get('buyer', ''))}")


def _tg_join(sender: str, code: str, name: str) -> None:
    lock = "tg" + sender
    if store.auth_locked(lock):
        _safe_send(T.send_text, sender, "Too many wrong join codes. Please try again in 15 minutes.")
        return
    rec = store.tg_user(sender)
    if not code:
        if rec:  # already set up: say hello again
            _use_business(rec["biz"])
            r = rec["role"]
            msg = (HELP_OWNER if r == "owner" else HELP_STAFF if r == "staff" else
                   "Hi again. Payment reminders from {shop} come here, only after the owner approves them.")
            _safe_send(T.send_text, sender, msg.format(shop=_CTX["shop"], url=dash_url()) +
                       ("\nForgot your PIN? Just ask me for a new one." if r == "owner" else ""))
            return
        if not store.rate_ok("newbiz", LIMIT_NEW_BIZ):
            _safe_send(T.send_text, sender, "Sorry, the demo is full for today. Please try again tomorrow.")
            return
        shop = f"{(name or 'My').split()[0][:20]}'s business"
        biz, pin, inv = store.create_business(sender, shop)
        _use_business(biz)
        store.add_event("business_created", {"by": f"{name or 'Owner'} (owner)"})
        _safe_send(T.send_text, sender,
                   f"Welcome! I'm Ayesha, your khata assistant (an AI assistant). I've opened a private khata for "
                   f"{shop}; only you and the people you invite can see it.\n\n"
                   f"Your dashboard: {dash_url()}\nYour PIN: {pin}\n"
                   f"Keep the PIN private. Ask me any time for a new one.\n\n"
                   f"Send me a photo of a parchi to try it, or ask me anything.\n\n" + _invite_text(biz))
        return
    if (j := tg.join_role(code)):
        biz, r = DEMO_BIZ, j
    elif (inv := store.invite(code)):
        biz, r = inv["biz"], inv["role"]
    else:
        store.record_auth_fail(lock)
        _safe_send(T.send_text, sender, "That join link isn't valid. Ask the shop owner for a new one, "
                                        "or send /start to open your own khata.")
        return
    store.tg_set_role(sender, biz, r, name or r)
    _use_business(biz)
    store.add_event("phone_joined", {"by": f"{name or 'Someone'} ({r})", "role": r})
    if r == "buyer":
        _safe_send(T.send_text, sender, f"You're set up as a buyer of {_CTX['shop']}. Payment reminders will come "
                                        "here, and only after the owner approves them. (Ayesha, an AI assistant)")
    else:
        _safe_send(T.send_text, sender, (HELP_OWNER if r == "owner" else HELP_STAFF).format(shop=_CTX["shop"],
                                                                                           url=dash_url()))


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


def handle_message(m: dict, names: dict, url: str, process_photo, resolve) -> None:
    sender = wa.digits(m.get("from"))
    _CTX["url"] = url
    if TG and m.get("type") == "text":
        body = ((m.get("text") or {}).get("body") or "").strip()
        if body.startswith("/start"):
            if store.claim_message(str(m.get("id"))):
                _tg_join(sender, body[6:].strip(), names.get(sender) or "")
            return
    who = role(sender)
    if who is None:
        if TG and store.tg_user(sender) and store.claim_message(str(m.get("id"))):  # a joined buyer
            _safe_send(T.send_text, sender, f"Hi! I'm Ayesha (an AI assistant). Payment reminders from "
                                            f"{_CTX['shop']} come here; for anything else, please contact the shop.")
        elif TG and not store.tg_user(sender) and store.claim_message(str(m.get("id"))):
            _safe_send(T.send_text, sender, "Hi, I'm Ayesha, a khata assistant. Send /start to open your own "
                                            "khata, or use the join link your shop owner sent you.")
        return  # WhatsApp: unknown number ignored, nothing stored
    if not store.claim_message(str(m.get("id"))):
        return  # Meta retry
    label = "Owner" if who == "owner" else f"{(names.get(sender) or 'Staff')[:30]} (staff)"
    mtype = m.get("type")

    if mtype in ("image", "document"):
        media = m.get(mtype) or {}
        if not store.rate_ok(f"photos#{store.BIZ}", LIMIT_PHOTOS if store.BIZ != DEMO_BIZ else 150):
            _safe_send(T.send_text, sender, "That's the photo limit for today on this demo. Please try tomorrow.")
            return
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
                       f"{_problem_lines(e)}\nFix it on the dashboard: {dash_url()}#check",
                       [(f"retake:{e['id']}", "Ask new photo")])
        return

    bid = ""
    if mtype == "interactive" and who == "owner":
        bid = ((m.get("interactive") or {}).get("button_reply") or {}).get("id", "")
    elif mtype == "text" and who == "owner" and not TG:  # typed replies stand in for buttons (WhatsApp sandboxes)
        typed = ((m.get("text") or {}).get("body") or "").strip().lower().strip(".!'\"")
        if typed in ("yes", "yes, send all", "yes send all", "send", "send all", "haan"):
            bid = "remind:approve"
        elif typed in ("ask new photo", "new photo", "retake"):
            flagged = sorted((e for e in store.entries() if e.get("status") == "needs_check"),
                             key=lambda e: e["created_at"], reverse=True)
            bid = f"retake:{flagged[0]['id']}" if flagged else "retake:none"
    if bid:
        if bid == "reset:confirm" and who == "owner":
            _reset_business(sender)
        elif bid == "reset:cancel":
            _safe_send(T.send_text, sender, "Okay, nothing was deleted.")
        elif bid.startswith("retake:"):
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
            _do(sender, who, "today")
        elif who == "owner" and text in ("reminders", "reminder", "yaad"):
            _do(sender, who, "reminders")
        elif TG:
            body = ((m.get("text") or {}).get("body") or "").strip()
            if not store.rate_ok(f"chat#{sender}", LIMIT_CHAT):
                _safe_send(T.send_text, sender, "I've reached today's chat limit for this demo. Parchi photos "
                                                "still work, and I'll be back to chatting tomorrow.")
                return
            try:
                action, reply = assistant.route(sender, who, _CTX["name"], _CTX["shop"], body)
            except Exception as ex:  # model unavailable: plain help instead of silence
                store.add_event("assistant_failed", {"by": "system", "error": str(ex)[:300]})
                action, reply = "help", ""
            if action == "none":
                _safe_send(T.send_text, sender, reply)
            else:
                _do(sender, who, action)
        else:
            _do(sender, who, "help")
        return

    if mtype == "audio":
        _safe_send(T.send_text, sender, "Voice notes are not supported yet. Please send a photo of the parchi.")
        return
    _safe_send(T.send_text, sender, "Please send a photo of the parchi.")


# ---------- actions (asked for in plain words; code checks the role) ----------

def _do(sender: str, who: str, action: str) -> None:
    help_text = (HELP_OWNER if who == "owner" else HELP_STAFF).format(shop=_CTX["shop"], url=dash_url())
    if action == "clear_chat":
        store.clear_chat(sender)
        _safe_send(T.send_text, sender, "Done, fresh chat. I've forgotten our conversation; the khata is unchanged.")
        return
    if who != "owner" or action == "help":
        _safe_send(T.send_text, sender, help_text)
        return
    if action == "today":
        s = ledger.summary(store.entries())
        _safe_send(T.send_text, sender,
                   f"Today so far:\nSales {rs(s['sales'])}\nCredit given {rs(s['udhaar'])}\n"
                   f"Cash received {rs(s['received'])}\nParchis {s['parchis']}\nTo check {s['needs_check']}\n{dash_url()}")
    elif action == "reminders":
        pending = [r for r in ledger.due_reminders(store.entries(), store.sent_reminders()) if not r["sent"]]
        if not pending:
            _safe_send(T.send_text, sender, "No payment reminders are due right now.")
        else:
            lines = "\n".join(f"- {r['buyer']}: {rs(r['amount'])}, due {r['due']}" for r in pending)
            _safe_send(T.send_buttons, sender, f"Payment reminders due:\n{lines}\nSend them now?",
                       [("remind:approve", "Yes, send all")])
    elif action == "dashboard_link":
        _safe_send(T.send_text, sender, f"Your dashboard: {dash_url()}\nIf you've lost the PIN, just ask me for a new one.")
    elif action == "new_pin":
        pin = store.new_pin(store.BIZ)
        store.add_event("pin_changed", {"by": "Owner"})
        _safe_send(T.send_text, sender, f"Your new dashboard PIN: {pin}\nThe old PIN no longer works.\n"
                                        f"Dashboard: {dash_url()}")
    elif action == "invite_links":
        _safe_send(T.send_text, sender, _invite_text(store.BIZ))
    elif action == "ask_new_photo":
        flagged = sorted((e for e in store.entries() if e.get("status") == "needs_check"),
                         key=lambda e: e["created_at"], reverse=True)
        if not flagged:
            _safe_send(T.send_text, sender, "There is no flagged parchi right now.")
        else:
            _safe_send(T.send_buttons, sender, f"Ask staff for a new photo of the {flagged[0].get('party_key') or ''} "
                                               f"parchi?", [(f"retake:{flagged[0]['id']}", "Ask new photo")])
    elif action == "delete_everything":
        what = ("reset the demo khata to fresh DEMO DATA" if store.BIZ == DEMO_BIZ
                else "delete every parchi, payment and reminder in your khata")
        _safe_send(T.send_buttons, sender, f"This will {what}, and clear our chat. It cannot be undone. Are you sure?",
                   [("reset:confirm", "Yes, delete"), ("reset:cancel", "No, keep it")])
    else:
        _safe_send(T.send_text, sender, help_text)


def _reset_business(sender: str) -> None:
    n = store.wipe_business(store.BIZ)
    store.clear_chat(sender)
    if store.BIZ == DEMO_BIZ:
        from . import app  # loaded already (app imports bot); seed lives with the pipeline
        app.seed()
        msg = "Done. The demo khata is back to fresh DEMO DATA and our chat is cleared."
    else:
        msg = "Done. Your khata is empty and our chat is cleared. Send a parchi photo whenever you're ready."
    store.add_event("business_reset", {"by": "Owner", "items": n})
    _safe_send(T.send_text, sender, msg)


# ---------- outbound reminders (only after owner approval) ----------

def reminder_text(r: dict) -> str:
    return (f"Assalam o Alaikum {r['buyer']}. This is a reminder from {_CTX['shop']}: "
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
