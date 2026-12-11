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
                       f"{_problem_lines(e)}\nReply with the right number and I'll fix it, or ask {label.split(' (')[0]} "
                       f"for a clearer photo. Dashboard: {dash_url()}#check",
                       [(f"retake:{e['id']}", f"Ask {label.split(' (')[0][:12]} again")])
        return

    bid = ""
    if mtype == "interactive":
        bid = ((m.get("interactive") or {}).get("button_reply") or {}).get("id", "")
        if who != "owner" and not bid.startswith("entry:"):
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
        if bid == "entry:save":
            _save_pending(sender, label, False)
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
            return
        except Exception as ex:
            store.add_event("voice_reply_failed", {"by": "system", "error": str(ex)[:300]})
    if buttons:
        _safe_send(T.send_buttons, to, text, buttons)
    else:
        _safe_send(T.send_text, to, text)


def _understand(sender: str, who: str, label: str, text: str, spoken: bool) -> None:
    if not text:
        return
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
        built = _build_fix(res.get("fix") or {})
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
            _save_pending(sender, label, spoken, heard)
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
        _say(sender, res["reply"], spoken, heard=heard)
    else:
        if spoken and heard:
            _safe_send(T.send_text, sender, f"Aap ne kaha: {heard}")
        _do(sender, who, action)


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


def _build_fix(fx: dict) -> dict | str:
    """Owner's correction -> patch for app.resolve. Code applies it to a copy and re-checks the maths first."""
    from .checks import check_parchi
    e = store.get_entry(str(fx.get("entry_id") or ""))
    if not e:
        return "Kaunsi entry theek karni hai? Party ka naam ya bill number bata dein."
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
    return {"fix": True, "entry_id": e["id"], "patch": patch,
            "summary": {"fixing": e.get("party_key"), "patch": patch},
            "readback": f"Pehle:\n{before}\n\nBaad mein:\n{after}\n\n{verdict}\nYe correction save karun?",
            "spoken": f"{_speak_name(e.get('party_key') or '')} wali entry. {verdict.splitlines()[0]} Save kar doon?"}


def _save_pending(sender: str, label: str, spoken: bool, heard: str = "") -> None:
    p = store.get_pending(sender)
    if not p:
        _say(sender, "Abhi koi entry save hone ke liye ruki hui nahi hai.", spoken, heard=heard)
        return
    store.clear_pending(sender)
    from . import app  # already loaded (app imports bot)
    if p.get("fix"):
        e = app.resolve(p["entry_id"], "accept", p["patch"], f"{label} (chat)")
        done = "Correction save ho gayi. Hisaab ab match karta hai." if e["status"] == "resolved" else \
            "Correction save ho gayi, lekin hisaab ab bhi match nahi karta. Dashboard par dekh lein."
        _say(sender, done + "\n\n" + _card(e["fields"], e.get("party_key") or "", e.get("kind", "sale")), spoken,
             heard=heard, speech=done)
        return
    e = app.book_told(p["fields"], p["kind"], label, sender, f"{CHANNEL} {'voice' if spoken else 'chat'}")
    warn = "".join(f"\nNote: {w}" for w in e.get("warnings") or [])
    card = _card(e["fields"], e.get("party_key") or "", e["kind"], ledger.entry_udhaar(e) if e["kind"] == "sale" else None,
                 e.get("due_date"))
    _say(sender, f"Saved in the khata.\n\n{card}{warn}", spoken, heard=heard,
         speech="Entry save ho gayi." + (" Ek baat note kar lein: " + e["warnings"][0] if e.get("warnings") else ""))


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
