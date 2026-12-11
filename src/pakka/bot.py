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

import json
import os
import re

from . import assistant, ledger, numwords, store, telegram_tg as tg, twilio_wa, vonage_wa, voice, whatsapp as wa
from .checks import _int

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
LIMIT_CHAT = 80          # assistant replies per phone per day
LIMIT_VOICE = 40         # voice notes per phone per day
LIMIT_NEW_BIZ = 40       # new businesses per day across the bot
_CTX = {"url": "", "shop": SHOP, "name": ""}

HELP_STAFF = ("Hi, I'm Ayesha, the khata assistant for {shop} (I'm an AI assistant).\n"
              "Send me a clear photo of each parchi and I'll check the maths and put it in the khata.\n"
              "For a purchase parchi, write 'purchase' in the caption. You can also just talk to me.")
HELP_OWNER = ("Hi, I'm Ayesha, your khata assistant (an AI assistant).\n"
              "Your staff send me parchi photos; I check the maths and book them. I only bother you when "
              "something doesn't add up.\n"
              "Send me parchi photos yourself, or just tell me a sale or payment in your own words. If you have "
              "salesmen, I can give you a staff link so their parchi photos come straight into your khata.\n"
              "Ask me anything: today's numbers, who owes what, a correction, reminders, a new dashboard PIN.\n"
              "Dashboard: {url}")
RETAKE_TIPS = "Please send a new photo: parchi flat on a table, good light, whole parchi in the frame, no shadow."


def rs(n) -> str:
    return "-" if n is None else f"Rs {numwords.pk_digits(int(n))}"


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


def _first(name: str) -> str:
    return (name or "").split()[0][:20] if name else ""


def _owner_welcome(name: str, pin: str, spin: str, biz: str) -> str:
    inv = (store.business(biz) or {}).get("invites") or {}
    staff = _link(inv.get("staff", "")) if biz != DEMO_BIZ else _link(tg.JOIN.get("staff", ""))
    return (f"Assalam o Alaikum {_first(name)}! Main Ayesha hoon, aapki khata assistant (AI). Aapka private khata "
            f"tayyar hai, sirf aap aur aap ke bulaye hue log ise dekh sakte hain.\n\n"
            f"Dashboard: {dash_url()}\n"
            f"Owner PIN: {pin}  (sab kuch: hisaab, udhaar, reminders)\n"
            f"Staff PIN: {spin}  (staff sirf records dekh sakte hain)\n\n"
            f"Aap ke salesmen hain to unhein ye link bhej dein, unki parchiyan seedha aap ke khate mein aayengi:\n"
            f"{staff}\n\n"
            f"Shuru karne ke liye ek parchi ki photo bhejein, ya bas bata dein kya becha. Main samajh loongi.")


def _staff_welcome(name: str, spin: str | None) -> str:
    pin = (f"Staff PIN: {spin}" if spin else "Staff PIN apne owner se le lein.")
    return (f"Assalam o Alaikum {_first(name)}! Main Ayesha hoon, {_CTX['shop']} ki khata assistant (AI).\n\n"
            f"Parchi ki photo bhejein, ya bas bata dein kya becha ya kitni payment aayi. Main khate mein daal "
            f"doongi aur owner ko bata doongi. Aap sirf apni daali hui entries theek kar sakte hain.\n\n"
            f"Dashboard (sirf records): {dash_url()}\n{pin}")


ROLE_BUTTONS = [("role:owner", "Main owner hoon"), ("role:staff", "Main staff hoon")]
SEAT_BUTTONS = [("seat:owner", "Owner"), ("seat:staff", "Staff"), ("seat:buyer", "Buyer")]
_ROLE_NAME = {"owner": "Owner", "staff": "Staff", "buyer": "Buyer"}


def _choose_seat(chat: str, human: str, role: str, name: str) -> None:
    take = role.startswith("take:")
    role = role.split(":")[-1]
    """One person, several chats with Ayesha (private chat + groups), at most ONE chat per role, all tied to
    the business this person owns. Lets one phone show owner, staff and buyer side by side."""
    if role not in _ROLE_NAME or store.tg_user(chat):
        return
    mine = store.seats(human)
    priv = store.tg_user(human)  # their private chat with the bot, if any
    if priv and priv.get("role") in _ROLE_NAME:
        mine.setdefault(priv["role"], human)
    if role in mine and mine[role] != chat and not take:
        where = "aap ki private chat" if mine[role] == human else "aap ki doosri group chat"
        _safe_send(T.send_buttons, chat, f"{_ROLE_NAME[role]} ki chat pehle se hai ({where}). Har role ki sirf ek "
                                         f"chat ho sakti hai. {_ROLE_NAME[role]} ko is chat mein le aaun?",
                   [(f"seat:take:{role}", f"Haan, yahan {_ROLE_NAME[role]}")] +
                   [b for b in SEAT_BUTTONS if b[0].split(":")[1] not in mine][:2])
        return
    if role in mine and mine[role] != chat and take:  # move the role: the old chat loses it
        old = mine.pop(role)
        moved_biz = (store.tg_user(old) or {}).get("biz")
        store.unregister(old)
        if old == human:
            priv = None
        if role == "owner" and moved_biz:  # the same business moves with the owner role
            priv = {"role": "owner", "biz": moved_biz, "owner_of": moved_biz}
        _safe_send(T.send_text, old, f"{_ROLE_NAME[role]} ka kaam ab doosri chat mein hota hai. Yahan dobara shuru "
                                     "karne ke liye /start bhejein.")
    biz = (priv or {}).get("owner_of") or ((priv or {}).get("biz") if (priv or {}).get("role") == "owner" else None)
    if not biz and "owner" in mine:
        biz = (store.tg_user(mine["owner"]) or {}).get("biz")
    if role == "owner" and not biz:
        biz, pin, spin, _inv = store.create_business(chat, f"{_first(name) or 'My'}'s business")
        store.set_seat(human, "owner", chat)
        _use_business(biz)
        _safe_send(T.send_text, chat, _owner_welcome(name, pin, spin, biz))
        return
    if not biz:
        _safe_send(T.send_text, chat, "Pehle Owner ki chat banayein (mujhe private message karein ya kisi group mein "
                                      "Owner chunein). Phir yahan Staff ya Buyer chunein.")
        return
    store.tg_set_role(chat, biz, role, name or _ROLE_NAME[role], owner_of=biz)
    store.set_seat(human, role, chat)
    _use_business(biz)
    store.add_event("phone_joined", {"by": f"{name or 'Someone'} ({role}, demo chat)", "role": role})
    if role == "owner":
        _safe_send(T.send_text, chat, _owner_welcome(name, store.get_pin(biz, "owner"), store.get_pin(biz, "staff"), biz))
    elif role == "staff":
        _safe_send(T.send_text, chat, "Ye STAFF chat hai. " + _staff_welcome(name, store.get_pin(biz, "staff")))
    else:
        _safe_send(T.send_text, chat, f"Ye BUYER chat hai: {_CTX['shop']} ke payment reminders yahan aayenge, aur "
                                      "sirf owner ki approval ke baad. (Ayesha, AI assistant)")


def _choose_role(sender: str, choice: str, name: str) -> None:
    if store.tg_user(sender):
        return
    if choice == "owner":
        if not store.rate_ok("newbiz", LIMIT_NEW_BIZ):
            _safe_send(T.send_text, sender, "Maaf kijiye, aaj demo bhar gaya hai. Kal dobara koshish karein.")
            return
        biz, pin, spin, _inv = store.create_business(sender, f"{_first(name) or 'My'}'s business")
        _use_business(biz)
        store.add_event("business_created", {"by": f"{name or 'Owner'} (owner)"})
        _safe_send(T.send_text, sender, _owner_welcome(name, pin, spin, biz))
    elif choice == "staff":
        _safe_send(T.send_buttons, sender, "Staff ke tor par judne ke liye apne owner se staff link le lein, us link "
                                           "ko kholte hi aap unke khate se jud jayenge.\nSirf dekhna hai kaise kaam "
                                           "karta hai?", [("role:demostaff", "Demo staff ban kar dekhein")])
    elif choice == "demostaff":
        store.tg_set_role(sender, DEMO_BIZ, "staff", name or "Staff")
        _use_business(DEMO_BIZ)
        spin = store.new_pin(DEMO_BIZ, "staff")
        store.add_event("phone_joined", {"by": f"{name or 'Someone'} (staff)", "role": "staff"})
        _safe_send(T.send_text, sender, _staff_welcome(name, spin))


def _tg_join(sender: str, code: str, name: str) -> None:
    lock = "tg" + sender
    if store.auth_locked(lock):
        _safe_send(T.send_text, sender, "Bohat ghalat join codes aaye. 15 minute baad dobara koshish karein.")
        return
    rec = store.tg_user(sender)
    if not code:
        if rec:  # already set up: say hello again
            _use_business(rec["biz"])
            r = rec["role"]
            msg = (HELP_OWNER if r == "owner" else HELP_STAFF if r == "staff" else
                   "Hi again. Payment reminders from {shop} come here, only after the owner approves them.")
            _safe_send(T.send_text, sender, msg.format(shop=_CTX["shop"], url=dash_url()) +
                       ("\nPIN bhool gaye? Bas naya PIN maang lein." if r == "owner" else ""))
            return
        _safe_send(T.send_buttons, sender, "Assalam o Alaikum! Main Ayesha hoon, ek khata assistant (AI). Parchi ki "
                                           "photo ya aap ki baat se main pakka hisaab rakhti hoon.\n\n"
                                           "Pehle ye batayein, aap kaun hain?", ROLE_BUTTONS)
        return
    if (j := tg.join_role(code)):
        biz, r = DEMO_BIZ, j
    elif (inv := store.invite(code)):
        biz, r = inv["biz"], inv["role"]
    else:
        biz = r = None
    if rec and r and (rec.get("role") != r or rec.get("biz") != biz):
        _safe_send(T.send_text, sender, f"Ye chat pehle se {_ROLE_NAME.get(rec.get('role'), rec.get('role'))} ki hai, "
                                        "is liye link se iska role nahi badla. Doosra role chahiye to ek naya Telegram "
                                        "group banayein, us mein mujhe add karein aur wahan role chunein.")
        return
    if not r:
        store.record_auth_fail(lock)
        _safe_send(T.send_text, sender, "Ye join link sahi nahi hai. Apne owner se naya link maang lein, "
                                        "ya /start bhej kar apna khata kholein.")
        return
    store.tg_set_role(sender, biz, r, name or r, owner_of=(rec or {}).get("owner_of"))
    _use_business(biz)
    store.add_event("phone_joined", {"by": f"{name or 'Someone'} ({r})", "role": r})
    if r == "buyer":
        _safe_send(T.send_text, sender, f"Aap {_CTX['shop']} ke buyer ke tor par jud gaye hain. Payment reminders "
                                        "yahan aayenge, aur sirf owner ki approval ke baad. (Ayesha, AI assistant)")
    elif r == "staff":
        _safe_send(T.send_text, sender, _staff_welcome(name, store.new_pin(biz, "staff") if biz == DEMO_BIZ else None))
    else:
        _safe_send(T.send_text, sender, HELP_OWNER.format(shop=_CTX["shop"], url=dash_url()))


def _alert_owner(sender: str, text: str, buttons: list[tuple[str, str]] | None = None) -> None:
    """Tell the owner. On a one-phone demo (owner switched to staff mode) the alert shows in this chat, labelled."""
    o = owner()
    if o and o != sender:
        _safe_send(T.send_buttons, o, text, buttons) if buttons else _safe_send(T.send_text, o, text)
    elif (store.tg_user(sender) or {}).get("owner_of") == store.BIZ:
        _safe_send(T.send_text, sender, "Owner ko ye alert gaya:\n" + text)


def _switch(sender: str, who: str, to: str) -> None:
    rec = store.tg_user(sender) or {}
    if to == "staff" and who == "owner":
        store.tg_set_role(sender, store.BIZ, "staff", rec.get("name", ""), owner_of=rec.get("owner_of") or store.BIZ)
        store.clear_pending(sender)
        _safe_send(T.send_text, sender, "Ab aap STAFF mode mein hain (demo). Parchi bhejein ya entry batayein; owner ko "
                                        "alert jayega. Wapas aane ke liye kahein: owner mode.")
    elif to == "owner" and rec.get("owner_of") == store.BIZ:
        store.tg_set_role(sender, store.BIZ, "owner", rec.get("name", ""), owner_of=store.BIZ)
        store.clear_pending(sender)
        _safe_send(T.send_text, sender, "Wapas OWNER mode mein. Sab hisaab, alerts aur reminders aap ke paas.")
    else:
        _safe_send(T.send_text, sender, "Ye sirf is khate ke owner kar sakte hain.")


def _detailed(to: str, text: str) -> None:
    """Long answers end with an offer to explain them by voice."""
    if len(text) > 220 or text.count("\n") >= 3:
        store.set_last_message(to, text)
        _safe_send(T.send_buttons, to, text + "\n\nVoice message mein bataun?", [("voice:explain", "Haan, sunao")])
    else:
        _safe_send(T.send_text, to, text)


def _explain_by_voice(to: str) -> None:
    text = store.last_message(to)
    if not text:
        _safe_send(T.send_text, to, "Kaunsa message? Dobara pooch lein, main voice mein bata doongi.")
        return
    tg.send_action(to, "record_voice")
    try:
        said = assistant.explain(text)
        T.send_voice(to, voice.speak(said), "")
    except Exception as ex:
        store.add_event("voice_reply_failed", {"by": "system", "error": str(ex)[:300]})
        _safe_send(T.send_text, to, "Abhi voice nahi bana saki, thori der baad koshish karein.")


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


def _card(f: dict, party: str, kind: str, udh: int | None = None, due: str | None = None) -> str:
    """The entry as a small, scannable card. Built by code from code-checked numbers only."""
    label = {"sale": "Sale", "purchase": "Purchase", "payment": "Payment received", "expense": "Expense"}.get(kind, "Entry")
    bill = f"  |  Bill {f['bill_no']}" if f.get("bill_no") else ""
    rows = [f"{label}: {party}{bill}"]
    for ln in f.get("lines") or []:
        q, r, a = ln.get("qty"), ln.get("rate"), ln.get("amount")
        item = re.sub(r"^(bags?|bori|boriyan)\s+", "", str(ln.get("desc") or "").strip(), flags=re.I)
        qty = f"{q} {ln.get('unit') or 'bag'} " if q is not None else ""
        rate = f" x {numwords.pk_digits(int(r))}" if r is not None else ""
        rows.append(f"  {qty}{item}{rate} = {rs(a)}")
    paid = sum(_int(p.get("amount")) or 0 for p in f.get("payments") or [])
    if kind == "payment":
        rows.append(f"  Amount: {rs(paid)}")
        return "\n".join(rows)
    rows.append(f"Total: {rs(f.get('total'))}")
    if paid:
        rows.append(f"Paid: {rs(paid)}")
    if udh:
        rows.append(f"Udhaar: {rs(udh)}" + (f"  (due {due})" if due else ""))
    elif kind == "sale" and f.get("total"):
        rows.append("Fully paid")
    return "\n".join(rows)


def receipt(e: dict) -> str:
    """Reply to the sender after a photo, built by code from checked numbers (never by the AI)."""
    f = e.get("fields") or {}
    card = _card(f, e.get("party_key") or "Unknown party", e.get("kind", "sale"), ledger.entry_udhaar(e),
                 e.get("due_date"))
    warn = "".join(f"\nNote: {w}" for w in e.get("warnings") or [])
    if e["status"] == "needs_check":
        return f"Hisaab match nahi ho raha:\n{_problem_lines(e)}\nOwner ko bata diya hai.\n\n{card}{warn}"
    if e["verdict"] == "VERIFIED":
        return f"Saved. Maths checked, sab sahi hai.\n\n{card}{warn}"
    return f"Saved. Is parchi par cross-check ke liye kuch nahi tha, owner ek nazar dekh lenge.\n\n{card}{warn}"


def _unreadable(e: dict) -> bool:
    probs = (e.get("check") or {}).get("problems") or []
    return any(p.get("check") == "readable" for p in probs)


_SENT: list[str] = []  # what the current chat received during this message (for Ayesha's memory)


def _safe_send(fn, *args):
    try:
        fn(*args)
        if len(args) > 1 and args[0] == _CTX.get("chat") and isinstance(args[1], str):
            _SENT.append(args[1])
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
    _CTX["msg_id"] = int(m.get("tg_msg_id") or 0)
    _CTX["chat"] = sender
    _SENT.clear()
    if TG and m.get("type") == "text":
        body = ((m.get("text") or {}).get("body") or "").strip()
        if body.startswith("/start"):
            if store.claim_message(str(m.get("id"))):
                _tg_join(sender, body[6:].strip(), names.get(sender) or "")
            return
    if TG and m.get("type") == "interactive" and not store.tg_user(sender):
        bid0 = ((m.get("interactive") or {}).get("button_reply") or {}).get("id", "")
        if bid0.startswith("role:") and store.claim_message(str(m.get("id"))):
            _choose_role(sender, bid0.split(":", 1)[1], names.get(sender) or "")
        elif bid0.startswith("seat:") and store.claim_message(str(m.get("id"))):
            _choose_seat(sender, wa.digits(m.get("human")), bid0.split(":", 1)[1], names.get(sender) or "")
        return
    if TG and tg.is_group(sender) and not store.tg_user(sender):  # a new group chat: which role is it for?
        if store.claim_message(str(m.get("id"))):
            _safe_send(T.send_buttons, sender, "Assalam o Alaikum! Main Ayesha hoon, khata assistant (AI).\n"
                                               "Ye chat kis ke liye hai?", SEAT_BUTTONS)
        return
    if m.get("type") == "joined":
        return
    if m.get("type") == "migrated":
        store.move_chat(sender, m["moved_to"])
        h = wa.digits(m.get("human"))
        st = store.seats(h)
        for r, k in list(st.items()):
            if k == sender:
                store.set_seat(h, r, m["moved_to"])
        return
    who = role(sender)
    if who is None:
        if TG and store.tg_user(sender) and store.claim_message(str(m.get("id"))):  # a joined buyer
            if m.get("type") == "text":
                _understand(sender, "buyer", "Buyer", ((m.get("text") or {}).get("body") or "").strip(), False)
            else:
                _safe_send(T.send_text, sender, f"Ji, main Ayesha hoon (AI). {_CTX['shop']} ke payment reminders yahan "
                                                "aate hain. Kisi aur kaam ke liye dukaan se rabta karein.")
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
        _remember(sender, who, "[sent a parchi photo]")
        if who != "owner" and e["status"] != "needs_check":
            _alert_owner(sender, f"{label.split(' (')[0]} ne parchi bheji (maths "
                         f"{'sahi' if e['verdict'] == 'VERIFIED' else 'check nahi ho saka'}):\n"
                         + _card(e.get("fields") or {}, e.get("party_key") or "", e.get("kind", "sale"),
                                 ledger.entry_udhaar(e), e.get("due_date")))
        if e["status"] == "needs_check" and who != "owner":
            f = e.get("fields") or {}
            _alert_owner(sender,
                       f"Check needed: {e.get('party_key') or 'a parchi'} from {label}, total {rs(f.get('total'))}.\n"
                       f"{_problem_lines(e)}\nReply with the right number and I'll fix it, or ask {label.split(' (')[0]} "
                       f"for a clearer photo. Dashboard: {dash_url()}#check",
                       [(f"retake:{e['id']}", f"Ask {label.split(' (')[0][:12]} again")])
        return

    bid = ""
    if mtype == "interactive":
        bid = ((m.get("interactive") or {}).get("button_reply") or {}).get("id", "")
        if who != "owner" and not bid.startswith(("entry:", "voice:")):
            bid = ""
    elif mtype == "text" and who == "owner" and not TG:  # typed replies stand in for buttons (WhatsApp sandboxes)
        typed = ((m.get("text") or {}).get("body") or "").strip().lower().strip(".!'\"")
        if typed in ("yes", "yes, send all", "yes send all", "send", "send all", "haan"):
            bid = "remind:approve"
        elif typed in ("ask new photo", "new photo", "retake"):
            flagged = sorted((e for e in store.entries() if e.get("status") == "needs_check"),
                             key=lambda e: e["created_at"], reverse=True)
            bid = f"retake:{flagged[0]['id']}" if flagged else "retake:none"
    if bid:
        _CTX["tap"] = bid
        if bid == "voice:explain":
            _explain_by_voice(sender)
        elif bid == "entry:save":
            _save_pending(sender, label, False, who=who)
        elif bid == "entry:cancel":
            store.clear_pending(sender)
            _safe_send(T.send_text, sender, "Theek hai, entry cancel kar di. Kuch save nahi hua.")
        elif bid == "reset:confirm" and who == "owner":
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
        _remember(sender, who, f"[tapped button: {bid.split(':')[0]}]")
        return

    if mtype == "text":
        text = ((m.get("text") or {}).get("body") or "").strip().lower().lstrip("/")  # Telegram menu: /today
        if who == "owner" and text in ("today", "aaj", "summary"):
            _do(sender, who, "today")
        elif who == "owner" and text in ("reminders", "reminder", "yaad"):
            _do(sender, who, "reminders")
        elif TG:
            _understand(sender, who, label, ((m.get("text") or {}).get("body") or "").strip(), False)
        else:
            _do(sender, who, "help")
        return

    if mtype == "audio":
        if not TG:
            _safe_send(T.send_text, sender, "Voice notes work on the live demo bot. Please send a photo of the parchi.")
            return
        au = m.get("audio") or {}
        if int(au.get("duration") or 0) > voice.MAX_SECONDS:
            _safe_send(T.send_text, sender, "Thora chhota voice note bhejein, dedh minute tak.")
            return
        if not store.rate_ok(f"voice#{sender}", LIMIT_VOICE):
            _safe_send(T.send_text, sender, "Aaj ke voice notes ki limit poori ho gayi. Likh kar bhej dein, main samajh loongi.")
            return
        tg.send_action(sender, "typing")
        try:
            wav, _secs = voice.ogg_to_wav(T.download_file(au.get("id", "")))
            known = sorted({e.get("party_key") for e in store.entries() if e.get("party_key")})
            heard = voice.transcribe(wav, "wav", list(ledger.CATALOG), [k.replace(" (DEMO)", "") for k in known])
        except Exception as ex:
            store.add_event("voice_failed", {"by": "system", "error": str(ex)[:300]})
            _safe_send(T.send_text, sender, "Maaf kijiye, awaaz theek se sun nahi saki. Dobara bhej dein ya likh dein.")
            return
        if not heard.replace("[unclear]", "").strip():
            _safe_send(T.send_text, sender, "Awaaz saaf nahi aayi. Thora phone ke qareeb ho kar dobara bolein.")
            return
        _understand(sender, who, label, heard, True)
        return
    _safe_send(T.send_text, sender, "Please send a photo of the parchi.")


# ---------- understanding (typed or spoken) ----------

def _say(to: str, text: str, spoken: bool, buttons: list[tuple[str, str]] | None = None, heard: str = "",
         speech: str | None = None) -> None:
    """Text, or for voice notes a voice reply (Polly) with the same words as its caption."""
    if spoken:
        try:
            tg.send_action(to, "record_voice")
            cap = (f"Aap ne kaha: {heard}\n\n" if heard else "") + text
            T.send_voice(to, voice.speak(speech or text), cap, buttons)
            if to == _CTX.get("chat"):
                _SENT.append(f"(voice note) {text}")
            return
        except Exception as ex:
            store.add_event("voice_reply_failed", {"by": "system", "error": str(ex)[:300]})
    if buttons:
        _safe_send(T.send_buttons, to, text, buttons)
    else:
        _safe_send(T.send_text, to, text)


def _remember(sender: str, who: str, user_said: str | None = None) -> None:
    """Keep Ayesha's memory true: the last assistant turn becomes exactly what this chat received."""
    if not _SENT:
        return
    key = f"{sender}:{who}"
    hist = store.chat_history(key)
    sent = " || ".join(_SENT)[:900]
    if user_said is not None:  # a tap or a photo (no model turn was saved)
        hist += [{"role": "user", "text": user_said}, {"role": "assistant", "text": sent}]
    elif hist and hist[-1]["role"] == "assistant":
        hist[-1]["text"] = sent
    store.save_chat(key, hist)


def _understand(sender: str, who: str, label: str, text: str, spoken: bool) -> None:
    if not text:
        return
    try:
        _understand_inner(sender, who, label, text, spoken)
    finally:
        _remember(sender, who)


def _understand_inner(sender: str, who: str, label: str, text: str, spoken: bool) -> None:
    if not store.rate_ok(f"chat#{sender}", LIMIT_CHAT):
        _safe_send(T.send_text, sender, "Aaj ki chat limit poori ho gayi. Parchi ki photo ab bhi kaam karegi.")
        return
    if not spoken:
        tg.send_action(sender, "typing")
    pending = store.get_pending(sender)
    try:
        res = assistant.route(sender, who, _CTX["name"], _CTX["shop"], text, spoken,
                              pending.get("summary") if pending else None)
        if pending:
            pending["summary"]["readback"] = pending.get("readback", "")
    except Exception as ex:  # model unavailable: plain help instead of silence
        store.add_event("assistant_failed", {"by": "system", "error": str(ex)[:300]})
        _do(sender, who, "help")
        return
    action, heard = res["action"], (res["heard"] if spoken else "")
    if action == "fix_entry":
        built = _build_fix(res.get("fix") or {}, who, sender)
        if isinstance(built, str):
            _say(sender, built, spoken, heard=heard)
            return
        store.put_pending(sender, built)
        _say(sender, built["readback"], spoken, [("entry:save", "Save fix"), ("entry:cancel", "Cancel")], heard,
             speech=built["spoken"])
    elif action == "record_entry":
        built = _build_entry(res.get("entry") or {})
        if isinstance(built, str):  # something needed is missing: ask for just that
            _say(sender, built, spoken, heard=heard)
            return
        store.put_pending(sender, built)
        _say(sender, built["readback"], spoken, [("entry:save", "Save"), ("entry:cancel", "Cancel")], heard,
             speech=built["spoken"])
    elif action == "confirm_pending":
        if pending and _is_plain_yes(heard or text):
            _save_pending(sender, label, spoken, heard, who=who)
        elif pending:  # not a clear yes: never save on a guess; show the entry again with buttons
            _say(sender, "Pehle wali entry abhi save nahi hui.\n\n" + pending.get("readback", ""), spoken,
                 [("entry:save", "Save"), ("entry:cancel", "Cancel")], heard,
                 speech="Pehle wali entry abhi save nahi hui. Save karun ya cancel?")
        else:
            _say(sender, "Abhi koi entry save hone ke liye ruki hui nahi hai.", spoken, heard=heard)
    elif action == "cancel_pending":
        store.clear_pending(sender)
        _say(sender, "Theek hai, entry cancel kar di. Kuch save nahi hua.", spoken, heard=heard)
    elif action == "none":
        if len(res["reply"]) > 220 or res["reply"].count("\n") >= 3:  # detailed: text + offer to explain by voice
            if spoken and heard:
                _safe_send(T.send_text, sender, f"Aap ne kaha: {heard}")
            _detailed(sender, res["reply"])
        else:
            _say(sender, res["reply"], spoken, heard=heard)
    elif action in ("switch_to_staff", "switch_to_owner"):
        _switch(sender, who, action.rsplit("_", 1)[1])
    elif action == "change_pin":
        _change_pin(sender, who, res.get("pin", ""), res.get("pin_for", "owner"))
    elif action == "remind_buyer" and who == "owner":
        _remind_one(sender, res.get("party", ""), spoken, heard)
    elif action == "reminders" and who == "owner":
        _remind_all(sender, spoken, heard)
    elif action == "set_reminder_plan" and who == "owner":
        _plan_reminders(sender, res.get("party", ""), res.get("days_before"), spoken, heard, res.get("shift_days"))
    elif action in ("premium_voice_on", "premium_voice_off") and who == "owner":
        on = action.endswith("_on")
        store.set_flag("premium_voice", on)
        used = store.add_chars(0)
        _safe_send(T.send_text, sender, ("Jessica ki awaaz ON. " if on else "Testing wali awaaz ON (Jessica band). ") +
                   f"Is mahine ElevenLabs par {used:,} / 10,000 characters istemal hue.")
    else:
        if spoken and heard:
            _safe_send(T.send_text, sender, f"Aap ne kaha: {heard}")
        _do(sender, who, action, res.get("pin_for", "owner"))
    if action != "none" and res.get("note") and res["note"] != res.get("reply"):
        _safe_send(T.send_text, sender, res["note"])  # the second thing they asked in the same message


_YES = re.compile(r"^(haan|han|haa|ha|hn|ji|jee|g|yes|yep|ok|okay|theek|thik|sahi|bilkul|done|save|kar|karo|do|de|"
                  r"dein|hai|he|h|ha ji|ji haan|haanji|hanji|kardo|kar do|save karo|theek hai|sahi hai|bilkul theek|"
                  r"aa|ho|hoya|ao|wo|haanji)$")


def _is_plain_yes(text: str) -> bool:
    """Code decides what counts as 'yes' for saving money entries: a short message made of yes-words only."""
    words = re.sub(r"[^a-z ]", " ", (text or "").lower()).split()
    return 0 < len(words) <= 5 and all(_YES.match(w) for w in words)


def _speak_name(party: str) -> str:
    p = re.sub(r"\(DEMO\)|\bM/S\b\.?|\bMS\b\.?", "", party, flags=re.I).strip(" .,")
    return p.title() if p.isupper() else p


def _build_entry(en: dict) -> dict | str:
    """Model's understanding -> fields. CODE does every multiplication and total. Returns a question if
    something needed is missing (never guesses)."""
    kind = en.get("kind") if en.get("kind") in ("sale", "purchase", "payment") else "sale"
    party = str(en.get("party") or "").strip()[:60]
    if not party:
        return {"sale": "Kis party ko diya?", "purchase": "Kis supplier se aaya?",
                "payment": "Kis se payment mili?"}[kind]
    method = str(en.get("method") or "cash")[:12]
    paid = _int(en.get("paid")) or 0
    if kind == "payment":
        if paid <= 0:
            return f"{party} se kitni raqam mili?"
        f = {"doc_type": "told", "bill_no": None, "party": party, "lines": [], "total": 0, "total_in_words": None,
             "payments": [{"method": method, "amount": paid}], "balance": -paid, "signed": False, "unclear": []}
        owes = next((b["balance"] for b in ledger.buyers(store.entries()) if b["name"].lower() == party.lower()), None)
        after = f"\nIs ke baad {party} ka baqi: {rs(max(owes - paid, 0))}" if owes is not None else ""
        return {"kind": kind, "fields": f, "summary": {"kind": kind, "party": party, "paid": paid},
                "readback": f"Ye entry save karun?\n\n{_card(f, party, kind)}{after}",
                "spoken": f"{_speak_name(party)} se {paid} rupay {method} mile. Save kar doon?",
                "readback_only": True}
    lines = []
    for ln in en.get("lines") or []:
        item = str(ln.get("item") or "").strip()[:60]
        q, r, a = _int(ln.get("qty")), _int(ln.get("rate")), _int(ln.get("amount"))
        if a is None and q is not None and r is not None:
            a = q * r
        if not item or a is None:
            return f"{item or 'Maal'} ka rate ya total kya tha?"
        lines.append({"desc": item, "qty": q, "unit": ln.get("unit") or ("bag" if q else None), "rate": r, "amount": a})
    if not lines:
        return "Kya maal tha? Kitne bag aur kis rate par?"
    total = sum(x["amount"] for x in lines)
    if paid > total:
        return f"Total {rs(total)} hai lekin payment {rs(paid)} bata rahe hain. Sahi raqam kya hai?"
    f = {"doc_type": "told", "bill_no": None, "party": party, "lines": lines, "total": total, "total_in_words": None,
         "payments": [{"method": method, "amount": paid}] if paid else [], "balance": total - paid,
         "signed": False, "unclear": []}
    udh = total - paid if kind == "sale" else None
    items = ", ".join(f"{x['qty'] or ''} {x['unit'] or ''} {x['desc']}".strip() +
                      (f" {x['rate']} ke rate par" if x["rate"] else "") for x in lines)
    to_from = "ko" if kind == "sale" else "se"
    spoken = (f"{_speak_name(party)} {to_from} {items}. Total {total} rupay." +
              (f" {paid} rupay {method}," if paid else "") +
              (f" baqi {udh} rupay udhaar." if udh else (" Poori payment ho gayi." if kind == "sale" else "")) +
              " Save kar doon?")
    return {"kind": kind, "fields": f, "summary": {"kind": kind, "party": party, "lines": lines, "paid": paid},
            "readback": "Ye entry save karun?\n\n" + _card(f, party, kind, udh), "spoken": spoken}


def _build_fix(fx: dict, who: str = "owner", sender: str = "") -> dict | str:
    """A correction -> patch for app.resolve. Code applies it to a copy and re-checks the maths first.
    Staff may only correct entries their own phone added."""
    from .checks import check_parchi
    e = store.get_entry(str(fx.get("entry_id") or ""))
    if not e:
        return "Kaunsi entry theek karni hai? Party ka naam ya bill number bata dein."
    if who != "owner" and e.get("sender_wa") != sender:
        return "Aap sirf apni daali hui entries theek kar sakte hain. Is entry ke liye owner se baat karein."
    old_lines = json.loads(json.dumps((e.get("fields") or {}).get("lines") or []))
    old_total = (e.get("fields") or {}).get("total")
    f = json.loads(json.dumps(e.get("fields") or {}))
    lines = f.get("lines") or []
    patch: dict = {}
    for ch in fx.get("lines") or []:
        i = (_int(ch.get("index")) or 0) - 1
        if not 0 <= i < len(lines):
            return f"Is parchi mein {len(lines)} lines hain. Kaunsi line?"
        for k in ("qty", "rate", "amount"):
            if _int(ch.get(k)) is not None:
                lines[i][k] = _int(ch.get(k))
        if lines[i].get("qty") is not None and lines[i].get("rate") is not None and _int(ch.get("amount")) is None \
                and (_int(ch.get("qty")) is not None or _int(ch.get("rate")) is not None):
            lines[i]["amount"] = lines[i]["qty"] * lines[i]["rate"]  # qty or rate changed: code recomputes the line
    if fx.get("lines"):
        patch["lines"] = [{k: l.get(k) for k in ("qty", "rate", "amount")} for l in lines]
    for k in ("total", "party", "bill_no"):
        if fx.get(k) not in (None, ""):
            patch[k] = _int(fx[k]) if k == "total" else str(fx[k])[:60]
            f[k] = patch[k]
    if not patch:
        return "Kya theek karna hai? Sahi number bata dein."
    f["lines"] = lines
    v = check_parchi(f)
    before = _card(e.get("fields") or {}, e.get("party_key") or "", e.get("kind", "sale"))
    after = _card(f, patch.get("party") or e.get("party_key") or "", e.get("kind", "sale"))
    verdict = ("Ab hisaab match karta hai." if v.status != "FAILED" else
               "Hisaab ab bhi match nahi karta:\n" + "\n".join(f"- {x.detail}" for x in v.failures))
    changes = []
    for n, (a, b) in enumerate(zip(old_lines, lines), 1):
        d = [f"{k} {numwords.pk_digits(_int(a.get(k)) or 0)} se {numwords.pk_digits(_int(b.get(k)) or 0)}"
             for k in ("qty", "rate", "amount") if _int(a.get(k)) != _int(b.get(k))]
        if d:
            changes.append(f"line {n}: " + ", ".join(d))
    if "total" in patch and patch["total"] != old_total:
        changes.append(f"total {rs(old_total)} se {rs(patch['total'])}")
    for k in ("party", "bill_no"):
        if k in patch:
            changes.append(f"{k} ab {patch[k]}")
    return {"fix": True, "entry_id": e["id"], "patch": patch, "changes": changes,
            "summary": {"fixing": e.get("party_key"), "patch": patch},
            "readback": f"Pehle:\n{before}\n\nBaad mein:\n{after}\n\n{verdict}\nYe correction save karun?",
            "spoken": f"{_speak_name(e.get('party_key') or '')} wali entry. {verdict.splitlines()[0]} Save kar doon?"}


def _save_pending(sender: str, label: str, spoken: bool, heard: str = "", who: str = "owner") -> None:
    p = store.get_pending(sender)
    if not p:
        _say(sender, "Abhi koi entry save hone ke liye ruki hui nahi hai.", spoken, heard=heard)
        return
    store.clear_pending(sender)
    from . import app  # already loaded (app imports bot)
    if p.get("plan"):
        for name, n in p["plan"]["days_by_buyer"].items():
            store.set_reminder_plan(name, int(n), "Owner")
        store.add_event("reminder_plan_set", {"by": "Owner", "buyers": len(p["plan"]["days_by_buyer"])})
        _say(sender, f"Set ho gaya. Main yaad rakhoongi, aur us din subah aap se poochh kar reminder bhejoongi.",
             spoken, heard=heard)
        return
    if p.get("remind_all"):
        b = buyer()
        to = b or owner() or sender
        n = 0
        today = ledger.now_pkt().date().isoformat()
        for r in p["remind_all"][:50]:
            text = r["text"] if b else f"[Preview: buyer ki chat abhi nahi judi. {r['buyer']} ko ye jata:]\n{r['text']}"
            if _safe_send(T.send_text, to, text):
                n += 1
                store.mark_reminder(f"{today}#{r['buyer']}", "Owner")
        store.add_event("reminders_approved", {"by": "Owner", "count": len(p["remind_all"]), "sent": n})
        _say(sender, f"Bhej diye: {n} buyers ko reminder.", spoken, heard=heard)
        return
    if p.get("remind"):
        r = p["remind"]
        b = buyer()
        to = b or owner() or sender
        text = r["text"] if b else f"[Preview: buyer ki chat abhi nahi judi. {r['buyer']} ko ye jata:]\n{r['text']}"
        ok = bool(_safe_send(T.send_text, to, text))
        store.add_event("reminder_sent", {"by": "Owner", "buyer": r["buyer"], "early": r.get("early", False)})
        _say(sender, f"{'Bhej diya' if ok else 'Bhej nahi saki'}: {r['buyer']} ko reminder"
             f"{' (due date se pehle)' if r.get('early') else ''}.", spoken, heard=heard)
        return
    if p.get("fix"):
        e = app.resolve(p["entry_id"], "accept", p["patch"], f"{label} (chat)")
        done = "Correction save ho gayi. Hisaab ab match karta hai." if e["status"] == "resolved" else \
            "Correction save ho gayi, lekin hisaab ab bhi match nahi karta. Dashboard par dekh lein."
        _say(sender, done + "\n\n" + _card(e["fields"], e.get("party_key") or "", e.get("kind", "sale")), spoken,
             heard=heard, speech=done)
        if who != "owner":
            _alert_owner(sender, f"{label.split(' (')[0]} ne {e.get('party_key') or ''} wali entry correct ki:\n- "
                         + "\n- ".join(p.get("changes") or ["numbers updated"]))
        return
    e = app.book_told(p["fields"], p["kind"], label, sender, f"{CHANNEL} {'voice' if spoken else 'chat'}")
    warn = "".join(f"\nNote: {w}" for w in e.get("warnings") or [])
    card = _card(e["fields"], e.get("party_key") or "", e["kind"], ledger.entry_udhaar(e) if e["kind"] == "sale" else None,
                 e.get("due_date"))
    _say(sender, f"Saved in the khata.\n\n{card}{warn}", spoken, heard=heard,
         speech="Entry save ho gayi." + (" Ek baat note kar lein: " + e["warnings"][0] if e.get("warnings") else ""))
    if who != "owner":
        _alert_owner(sender, f"{label.split(' (')[0]} ne entry add ki ({'voice' if spoken else 'chat'} se):\n{card}")


# ---------- actions (asked for in plain words; code checks the role) ----------

def _do(sender: str, who: str, action: str, pin_for: str = "owner") -> None:
    help_text = (HELP_OWNER if who == "owner" else HELP_STAFF).format(shop=_CTX["shop"], url=dash_url())
    if action == "clear_chat":
        store.clear_chat(sender)
        store.clear_pending(sender)
        if TG and _CTX.get("msg_id"):
            tg.clear_messages(sender, _CTX["msg_id"] + 1)
        _safe_send(T.send_text, sender, f"Nayi chat. Main Ayesha hoon, {_CTX['shop']} ki khata assistant. "
                                        "Bataiye kya karna hai? (Khata wesa hi hai, sirf chat saaf hui hai.)")
        return
    if action in ("show_pin", "dashboard_link"):
        if who == "owner" and pin_for != "staff":
            _safe_send(T.send_text, sender, f"Dashboard: {dash_url()}\nPIN: {store.get_pin(store.BIZ, 'owner')}\n"
                                            "PIN badalni ho to bata dein.")
        elif who == "owner":
            _safe_send(T.send_text, sender, f"Staff dashboard (sirf records): {dash_url()}\n"
                                            f"Staff PIN: {store.get_pin(store.BIZ, 'staff')}\nPIN badalni ho to bata dein.")
        else:
            _safe_send(T.send_text, sender, f"Dashboard (sirf records): {dash_url()}\n"
                                            f"PIN: {store.get_pin(store.BIZ, 'staff')}\nPIN badalni ho to owner se kahein.")
        return
    if who != "owner" or action == "help":
        _safe_send(T.send_text, sender, help_text)
        return
    if action == "today":
        s = ledger.summary(store.entries())
        _detailed(sender,
                   f"Today so far:\nSales {rs(s['sales'])}\nCredit given {rs(s['udhaar'])}\n"
                   f"Cash received {rs(s['received'])}\nParchis {s['parchis']}\nTo check {s['needs_check']}\n{dash_url()}")
    elif action == "reminders":
        _remind_all(sender)
    elif action == "dashboard_link":
        _safe_send(T.send_text, sender, f"Your dashboard: {dash_url()}\nIf you've lost the PIN, just ask me for a new one.")
    elif action == "invite_links":
        _safe_send(T.send_text, sender, _invite_text(store.BIZ))
    elif action == "ask_new_photo":
        flagged = sorted((e for e in store.entries() if e.get("status") == "needs_check"),
                         key=lambda e: e["created_at"], reverse=True)
        if not flagged:
            _safe_send(T.send_text, sender, "Abhi koi parchi check ke liye ruki hui nahi hai.")
        elif not (flagged[0].get("sender_wa") and flagged[0]["sender_wa"] != sender):
            _safe_send(T.send_text, sender, f"{flagged[0].get('party_key') or 'Ye'} parchi kisi staff ne nahi bheji, "
                                            "is liye nayi photo kis se mangwaun? Mujhe sahi number bata dein, main "
                                            "theek kar deti hoon. Ya khud nayi photo bhej dein.")
        else:
            _safe_send(T.send_buttons, sender, f"{flagged[0].get('sent_by') or 'Staff'} se {flagged[0].get('party_key') or ''}"
                                               f" parchi ki nayi photo mangwaun?",
                       [(f"retake:{flagged[0]['id']}", "Haan, mangwao")])
    elif action == "delete_everything":
        what = ("reset the demo khata to fresh DEMO DATA" if store.BIZ == DEMO_BIZ
                else "delete every parchi, payment and reminder in your khata")
        _safe_send(T.send_buttons, sender, f"This will {what}, and clear our chat. It cannot be undone. Are you sure?",
                   [("reset:confirm", "Yes, delete"), ("reset:cancel", "No, keep it")])
    else:
        _safe_send(T.send_text, sender, help_text)


def _change_pin(sender: str, who: str, pin: str, pin_for: str) -> None:
    """Set a PIN to the digits the owner chose. Code validates; nothing random."""
    if who != "owner":
        _safe_send(T.send_text, sender, "PIN sirf owner badal sakte hain.")
        return
    pin = re.sub(r"\D", "", pin or "")
    pin_for = "staff" if pin_for == "staff" else "owner"
    if len(pin) != 4:
        _safe_send(T.send_text, sender, "PIN 4 digits ka hona chahiye, jaise 4821. Kya rakhna hai?")
        return
    other = store.get_pin(store.BIZ, "owner" if pin_for == "staff" else "staff")
    if pin == other:
        _safe_send(T.send_text, sender, "Owner aur staff ka PIN alag hona chahiye. Koi aur 4 digits bata dein.")
        return
    store.set_pin(store.BIZ, pin_for, pin)
    store.add_event("pin_changed", {"by": "Owner", "role": pin_for})
    _safe_send(T.send_text, sender, f"Ho gaya. {'Owner' if pin_for == 'owner' else 'Staff'} PIN ab {pin} hai.\n"
                                    f"Dashboard: {dash_url()}")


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

def _nice_date(iso: str | None) -> str:
    from datetime import date as _d
    try:
        d = _d.fromisoformat(iso or "")
        return f"{d.day} {d.strftime('%B')}"
    except ValueError:
        return iso or ""


def warm_reminder(name: str, amount: int, due: str | None, early: bool) -> str:
    """The message a buyer receives: warm, short, numbers from the ledger (code), never from the model."""
    who = _speak_name(name)
    if early:
        body = (f"{_CTX['shop']} ki taraf se ek chhoti si yaad dihani: aap ki {rs(amount)} ki payment "
                f"{_nice_date(due)} ko due hogi. Abhi waqt hai, bas pehle se bata diya taake aap ko aasani rahe.")
    else:
        body = (f"{_CTX['shop']} ki taraf se yaad dihani: aap ki {rs(amount)} ki payment {_nice_date(due)} ko due "
                f"{'thi' if due and due < ledger.now_pkt().date().isoformat() else 'hai'}. Jab suhoolat ho, ada kar dijiye.")
    return (f"Assalam o Alaikum {who} sahab, umeed hai aap khairiyat se honge.\n{body}\n"
            f"Shukriya! (Ayesha, {_CTX['shop']} ki AI assistant)")


def reminder_text(r: dict) -> str:
    return warm_reminder(r["buyer"], r["amount"], r.get("due"), False)


def _plan_reminders(sender: str, party: str, days, spoken: bool, heard: str, shift=None) -> None:
    """WHEN a buyer's reminder goes: n days before the due date (absolute) or the current reminder moved by
    `shift` days (relative, per buyer). Due dates never change. Code does the date maths; owner confirms."""
    import difflib
    days, shift = _int(days), _int(shift)
    if shift is None and (days is None or not 0 <= days <= 30):
        _say(sender, "Due date se kitne din pehle batana hai? Ya jo reminder set hai, us se kitne din pehle?",
             spoken, heard=heard)
        return
    owing = [b for b in ledger.buyers(store.entries()) if b["balance"] > 0 and b.get("next_due")]
    names = [b["name"] for b in owing]
    key = (party or "").strip().lower()
    if key in ("all", "sab", "sab buyers", "everyone", "*"):
        chosen = owing
    else:
        hit = [n for n in names if key and key in n.lower()] or difflib.get_close_matches(party or "", names, n=1, cutoff=0.5)
        chosen = [b for b in owing if hit and b["name"] == hit[0]]
    if not chosen:
        _say(sender, f"{party or 'Is buyer'} ka koi baqi nahi mila jis ki due date ho.", spoken, heard=heard)
        return
    plans = store.reminder_plans()

    def rule(n: int) -> str:
        return "due wale din" if n == 0 else f"due se {n} din pehle"
    rows, new_days, bad = [], {}, []
    for b in chosen:
        cur = plans.get(b["name"], ledger.DEFAULT_REMIND_DAYS)
        new = cur + shift if shift is not None else days
        if not 0 <= new <= 30:
            bad.append(b["name"])
            continue
        old_on, new_on = ledger.remind_on(b["next_due"], cur), ledger.remind_on(b["next_due"], new)
        move = ("koi badlao nahi" if new == cur else f"{new - cur} din jaldi" if new > cur else f"{cur - new} din der se")
        rows.append(f"- {b['name']} (due {_nice_date(b['next_due'])}): abhi {rule(cur)} ({_nice_date(old_on)}) -> "
                    f"naya {rule(new)} ({_nice_date(new_on)}), {move}")
        if new != cur:
            new_days[b["name"]] = new
    if bad and not rows:
        _say(sender, "Itna peeche ya aage reminder nahi ja sakta (due date ke din se 30 din pehle tak).", spoken, heard=heard)
        return
    if not new_days:
        _say(sender, "Ye pehle se yahi set hai, kuch badalne ki zaroorat nahi.\n" + "\n".join(rows), spoken, heard=heard)
        return
    q = "Reminder ka waqt badal doon? Due date wahi rahegi.\n" + "\n".join(rows)
    store.put_pending(sender, {"plan": {"days_by_buyer": new_days},
                               "summary": {"reminder_timing_change": new_days}, "readback": q})
    _say(sender, q, spoken, [("entry:save", "Haan, set kar do"), ("entry:cancel", "Nahi")], heard,
         speech=f"{len(new_days)} buyers ke reminder ka waqt badal raha hai, due date wahi rahegi. Set kar doon?")


def morning() -> int:
    """9 AM (EventBridge): for every business, if any buyer's reminder day has come, ASK the owner (rule 3)."""
    asked = 0
    for biz in sorted({i.get("biz") for i in store._query_pk(store.GPK, "TGUSER#") if i.get("role") == "owner"}):
        _use_business(biz)
        due = [r for r in ledger.due_reminders(store.entries(), store.sent_reminders(), plans=store.reminder_plans())
               if not r["sent"]]
        o = owner()
        if due and o:
            _remind_all(o, only=[r["buyer"] for r in due], intro="Subah bakhair! Aaj in buyers ka reminder ka din hai.")
            asked += 1
    return asked


def _remind_all(sender: str, spoken: bool = False, heard: str = "", only: list[str] | None = None,
                intro: str = "") -> None:
    """Every buyer who owes money (overdue, due soon, or not due yet), each with the right warm message.
    Nothing is sent until the owner says yes (button or a plain spoken/typed yes)."""
    es = store.entries()
    today = ledger.now_pkt().date().isoformat()
    sent_today = {r["buyer"] for r in ledger.due_reminders(es, store.sent_reminders(), plans=store.reminder_plans())
                  if r["sent"]}
    owing = [b for b in ledger.buyers(es) if b["balance"] > 0 and (only is None or b["name"] in only)]
    if not owing:
        _say(sender, "Kisi buyer ka koi baqi nahi hai, reminder ki zaroorat nahi.", spoken, heard=heard)
        return
    items, rows = [], []
    for b in owing:
        due = b.get("next_due")
        early = bool(due) and due > today
        state = ("overdue" if due and due < today else "aaj due" if due == today else
                 f"due {_nice_date(due)}, abhi nahi aayi" if early else "due date nahi")
        note = " (aaj pehle bhi bheja)" if b["name"] in sent_today else ""
        rows.append(f"- {b['name']}: {rs(b['balance'])}, {state}{note}")
        items.append({"buyer": b["name"], "amount": b["balance"], "due": due, "early": early,
                      "text": warm_reminder(b["name"], b["balance"], due, early)})
    q = ((intro + "\n") if intro else "") + (f"In {len(items)} buyers ka baqi hai:\n" + "\n".join(rows) +
         "\n\nJin ki due date abhi nahi aayi, unhein 'pehle se yaad dihani' wala narm message jayega. Sab ko bhej doon?")
    store.put_pending(sender, {"remind_all": items, "summary": {"reminders_to": [i["buyer"] for i in items]},
                               "readback": q})
    _say(sender, q, spoken, [("entry:save", "Haan, sab ko bhej do"), ("entry:cancel", "Nahi")], heard,
         speech=f"{len(items)} buyers ka baqi hai. Sab ko narm sa reminder bhej doon?")


def _remind_one(sender: str, party: str, spoken: bool, heard: str) -> None:
    """One buyer, any time (also before the due date). Always asks the owner first (rule 3)."""
    import difflib
    owing = [b for b in ledger.buyers(store.entries()) if b["balance"] > 0]
    names = [b["name"] for b in owing]
    key = (party or "").strip().lower()
    hit = [n for n in names if key and key in n.lower()] or \
        difflib.get_close_matches(party or "", names, n=1, cutoff=0.5)
    if not hit:
        _say(sender, f"{party or 'Is buyer'} ka koi baqi nahi mila, reminder ki zaroorat nahi.", spoken, heard=heard)
        return
    b = next(x for x in owing if x["name"] == hit[0])
    due = b.get("next_due")
    early = bool(due) and due > ledger.now_pkt().date().isoformat()
    msg = warm_reminder(b["name"], b["balance"], due, early)
    q = (f"{b['name']} ki {rs(b['balance'])} ki payment {_nice_date(due)} ko due hai, abhi due date nahi aayi. "
         f"Phir bhi pehle se reminder bhej doon?" if early else
         f"{b['name']} ka {rs(b['balance'])} baqi hai (due {_nice_date(due)}). Reminder bhej doon?")
    store.put_pending(sender, {"remind": {"buyer": b["name"], "amount": b["balance"], "due": due, "early": early,
                                          "text": msg},
                               "summary": {"reminder_to": b["name"], "amount": b["balance"], "early": early},
                               "readback": f"{q}\n\nYe message jayega:\n{msg}"})
    _say(sender, f"{q}\n\nYe message jayega:\n{msg}", spoken, [("entry:save", "Haan, bhej do"),
                                                                ("entry:cancel", "Nahi")], heard, speech=q)


def send_reminders(approved_by: str, keys: list[str] | None = None) -> int:
    """Called only from an owner action. Buyers in DEMO DATA have no real numbers, so the
    message goes to DEMO_BUYER_NUMBER, or to the owner as a preview if that is not set."""
    pending = [r for r in ledger.due_reminders(store.entries(), store.sent_reminders(), plans=store.reminder_plans())
               if not r["sent"]]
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
