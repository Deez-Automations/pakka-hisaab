import hashlib
import hmac
import json
import os
import unittest

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ["META_APP_SECRET"] = "test-secret"
os.environ["WA_VERIFY_TOKEN"] = "verify-me"
os.environ["OWNER_NUMBER"] = "920000000001"
os.environ["STAFF_NUMBERS"] = "920000000002, 920000000003"

from pakka import app, bot, whatsapp as wa  # noqa: E402


def sign(raw: bytes, secret="test-secret") -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class Signature(unittest.TestCase):
    def test_valid(self):
        raw = b'{"entry":[]}'
        self.assertTrue(wa.valid_signature(raw, sign(raw)))

    def test_wrong_secret_or_tampered(self):
        raw = b'{"entry":[]}'
        self.assertFalse(wa.valid_signature(raw, sign(raw, "other")))
        self.assertFalse(wa.valid_signature(raw + b" ", sign(raw)))
        self.assertFalse(wa.valid_signature(raw, None))
        self.assertFalse(wa.valid_signature(raw, "md5=abc"))

    def test_webhook_rejects_unsigned_post(self):
        ev = {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/webhook",
              "headers": {}, "body": json.dumps({"entry": []})}
        self.assertEqual(app.handler(ev, None)["statusCode"], 401)

    def test_webhook_signed_post_without_messages_is_acknowledged(self):
        body = json.dumps({"entry": [{"changes": [{"value": {"statuses": [{}]}}]}]})
        ev = {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/webhook",
              "headers": {"X-Hub-Signature-256": sign(body.encode())}, "body": body}
        self.assertEqual(app.handler(ev, None)["statusCode"], 200)

    def test_verify_handshake(self):
        ok = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "123"}
        self.assertEqual(wa.verify_challenge(ok), "123")
        self.assertIsNone(wa.verify_challenge({**ok, "hub.verify_token": "nope"}))

    def test_async_job_not_reachable_from_url(self):
        # a URL event always has requestContext, so a body can never trigger the internal job
        ev = {"requestContext": {"http": {"method": "GET"}}, "rawPath": "/x", "pakka_job": "wa_inbound"}
        self.assertEqual(app.handler(ev, None)["statusCode"], 404)


class Bot(unittest.TestCase):
    def test_roles(self):
        self.assertEqual(bot.role("920000000001"), "owner")
        self.assertEqual(bot.role("920000000003"), "staff")
        self.assertIsNone(bot.role("929999999999"))

    def test_unknown_sender_ignored_before_any_storage(self):
        called = []
        bot.handle_message({"from": "929999999999", "id": "x", "type": "text", "text": {"body": "hi"}},
                            {}, "https://x/", lambda *a: called.append(a), lambda *a: called.append(a))
        self.assertEqual(called, [])

    def test_caption_kind(self):
        self.assertEqual(bot.kind_from_caption("Purchase from supplier"), "purchase")
        self.assertEqual(bot.kind_from_caption("kharcha"), "expense")
        self.assertEqual(bot.kind_from_caption(None), "sale")

    def test_receipt_is_built_from_checked_numbers(self):
        e = {"fields": {"total": 282200, "lines": [{"qty": 10, "desc": "Bags PPCO"}], "payments": [], "balance": 282200},
             "party_key": "Demo Traders (DEMO)", "status": "booked", "verdict": "VERIFIED", "kind": "sale",
             "due_date": "2026-12-26", "warnings": []}
        txt = bot.receipt(e)
        self.assertIn("Saved. Maths checked", txt)
        self.assertIn("Rs 2,82,200", txt)


if __name__ == "__main__":
    unittest.main()


class Twilio(unittest.TestCase):
    def test_signature(self):
        import base64
        from pakka import twilio_wa as tw
        url, params = "https://example.test/twilio", {"Body": "hi", "From": "whatsapp:+920000000002"}
        s = url + "".join(k + params[k] for k in sorted(params))
        good = base64.b64encode(hmac.new(b"tok", s.encode(), hashlib.sha1).digest()).decode()
        self.assertTrue(tw.valid_signature(url, params, good, "tok"))
        self.assertFalse(tw.valid_signature(url, {**params, "Body": "hacked"}, good, "tok"))
        self.assertFalse(tw.valid_signature(url, params, None, "tok"))

    def test_unsigned_twilio_post_rejected(self):
        ev = {"requestContext": {"http": {"method": "POST"}, "domainName": "example.test"}, "rawPath": "/twilio",
              "headers": {}, "body": "Body=hi&From=whatsapp%3A%2B920000000002"}
        self.assertEqual(app.handler(ev, None)["statusCode"], 401)

    def test_to_message(self):
        from pakka import twilio_wa as tw
        m = tw.to_message({"From": "whatsapp:+920000000002", "MessageSid": "SM1", "NumMedia": "1",
                           "MediaUrl0": "https://api.twilio.com/x", "MediaContentType0": "image/jpeg", "Body": "purchase"})
        self.assertEqual((m["from"], m["type"], m["image"]["caption"]), ("920000000002", "image", "purchase"))

    def test_media_only_from_twilio_api(self):
        from pakka import twilio_wa as tw
        with self.assertRaises(wa.WhatsAppError):
            tw.download_media("https://evil.example/steal")


class Vonage(unittest.TestCase):
    @staticmethod
    def jwt(raw: bytes, secret="sig", iat=None, tamper=False):
        import base64
        import time as _t
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        h, p = enc({"alg": "HS256", "typ": "JWT"}), enc({"iat": int(iat or _t.time()), "iss": "Vonage",
                                                         "payload_hash": hashlib.sha256(raw + (b"x" if tamper else b"")).hexdigest()})
        s = base64.urlsafe_b64encode(hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        return f"Bearer {h}.{p}.{s}"

    def test_jwt(self):
        from pakka import vonage_wa as vg
        raw = b'{"message_type":"text"}'
        self.assertTrue(vg.valid_jwt(self.jwt(raw), raw, "sig"))
        self.assertFalse(vg.valid_jwt(self.jwt(raw, "other"), raw, "sig"))
        self.assertFalse(vg.valid_jwt(self.jwt(raw, tamper=True), raw, "sig"))
        self.assertFalse(vg.valid_jwt(self.jwt(raw, iat=1), raw, "sig"))
        self.assertFalse(vg.valid_jwt(None, raw, "sig"))
        self.assertFalse(vg.valid_jwt("Bearer junk", raw, "sig"))

    def test_secret_path(self):
        from pakka import vonage_wa as vg
        self.assertTrue(vg.path_ok("/vonage/abc123", "abc123"))
        self.assertTrue(vg.path_ok("/vonage/abc123/status", "abc123"))
        self.assertFalse(vg.path_ok("/vonage/abc124", "abc123"))
        self.assertFalse(vg.path_ok("/vonage/", ""))

    def test_wrong_path_is_404(self):
        ev = {"requestContext": {"http": {"method": "POST"}, "domainName": "example.test"},
              "rawPath": "/vonage/guess", "headers": {}, "body": "{}"}
        self.assertEqual(app.handler(ev, None)["statusCode"], 404)

    def test_to_message(self):
        from pakka import vonage_wa as vg
        m, names = vg.to_message({"from": "920000000002", "message_uuid": "u1", "message_type": "image",
                                  "image": {"url": "https://api-us.nexmo.com/v3/media/x", "caption": "purchase"},
                                  "profile": {"name": "Bilal"}})
        self.assertEqual((m["from"], m["id"], m["type"], m["image"]["caption"]), ("920000000002", "vg-u1", "image", "purchase"))
        self.assertEqual(names, {"920000000002": "Bilal"})
        m, _ = vg.to_message({"from": "920000000001", "message_uuid": "u2", "message_type": "text", "text": "yes"})
        self.assertEqual(m["text"]["body"], "yes")
        m, _ = vg.to_message({"from": "920000000001", "message_uuid": "u3", "message_type": "reply",
                              "reply": {"id": "remind:approve", "title": "Yes"}})
        self.assertEqual(m["interactive"]["button_reply"]["id"], "remind:approve")

    def test_media_host_and_type(self):
        from pakka import vonage_wa as vg
        with self.assertRaises(wa.WhatsAppError):
            vg.download_media("https://evil.example/x")
        with self.assertRaises(wa.WhatsAppError):
            vg.download_media("http://api-us.nexmo.com/v3/media/x")
        self.assertEqual(vg._sniff(b"\xff\xd8\xff\xe0rest"), "jpeg")
        self.assertIsNone(vg._sniff(b"<html>"))


class Telegram(unittest.TestCase):
    def test_secret_header(self):
        from pakka import telegram_tg as tg
        self.assertTrue(tg.valid_secret("s3cret", "s3cret"))
        self.assertFalse(tg.valid_secret("guess", "s3cret"))
        self.assertFalse(tg.valid_secret(None, "s3cret"))
        self.assertFalse(tg.valid_secret("", ""))

    def test_unsigned_post_rejected(self):
        ev = {"requestContext": {"http": {"method": "POST"}, "domainName": "example.test"}, "rawPath": "/telegram",
              "headers": {}, "body": "{}"}
        self.assertEqual(app.handler(ev, None)["statusCode"], 401)

    def test_join_codes(self):
        from pakka import telegram_tg as tg
        join = {"owner": "own123", "staff": "stf456", "buyer": ""}
        self.assertEqual(tg.join_role("own123", join), "owner")
        self.assertEqual(tg.join_role(" stf456 ", join), "staff")
        self.assertIsNone(tg.join_role("", join))
        self.assertIsNone(tg.join_role("own12", join))

    def test_to_message(self):
        from pakka import telegram_tg as tg
        up = {"update_id": 7, "message": {"chat": {"type": "private", "id": 42}, "from": {"id": 42, "first_name": "Bilal"},
              "caption": "purchase", "photo": [{"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 900}]}}
        m, names, cq = tg.to_message(up)
        self.assertEqual((m["from"], m["id"], m["type"], m["image"]["id"], m["image"]["caption"]),
                         ("42", "tg-7", "image", "big", "purchase"))
        self.assertEqual((names, cq), ({"42": "Bilal"}, None))
        m, _, cq = tg.to_message({"update_id": 8, "callback_query": {"id": "c1", "from": {"id": 42}, "data": "remind:approve"}})
        self.assertEqual((m["interactive"]["button_reply"]["id"], cq), ("remind:approve", "c1"))
        m, _, _ = tg.to_message({"update_id": 9, "message": {"chat": {"type": "group", "id": -4012345678},
                                                             "from": {"id": 42}, "text": "/start@Pakka_Hisaab_bot"}})
        self.assertEqual((m["from"], m["human"], m["text"]["body"]), ("770004012345678", "42", "/start"))
        self.assertTrue(tg.is_group(m["from"]))
        self.assertEqual(tg._chat(m["from"]), -4012345678)
        self.assertEqual(tg._chat("42"), 42)
        m, _, _ = tg.to_message({"update_id": 10, "message": {"chat": {"type": "channel", "id": -1}, "text": "x"}})
        self.assertIsNone(m)


class Tenancy(unittest.TestCase):
    def test_pin_hash_is_salted(self):
        from pakka import store
        self.assertEqual(store.pin_hash("123456", "a"), store.pin_hash("123456", "a"))
        self.assertNotEqual(store.pin_hash("123456", "a"), store.pin_hash("123456", "b"))

    def test_set_biz_switches_partition(self):
        from pakka import store
        store.set_biz("b123")
        self.assertEqual((store.BIZ, store.PK), ("b123", "BIZ#b123"))
        store.set_biz("demo")
        self.assertEqual(store.PK, "BIZ#demo")


class ToldEntries(unittest.TestCase):
    def test_code_does_the_maths(self):
        b = bot._build_entry({"kind": "sale", "party": "Atif", "paid": 50000,
                              "lines": [{"item": "PPCO", "qty": 10, "rate": 18500}]})
        f = b["fields"]
        self.assertEqual((f["lines"][0]["amount"], f["total"], f["balance"]), (185000, 185000, 135000))
        self.assertIn("Udhaar: Rs 1,35,000", b["readback"])
        self.assertIn("Save kar doon?", b["spoken"])

    def test_missing_things_become_one_question(self):
        self.assertEqual(bot._build_entry({"kind": "sale", "lines": [{"item": "PPCO", "qty": 1, "rate": 1}]}),
                         "Kis party ko diya?")
        self.assertIn("rate", bot._build_entry({"kind": "sale", "party": "Atif", "lines": [{"item": "PPCO", "qty": 10}]}))
        self.assertIn("Sahi raqam", bot._build_entry({"kind": "sale", "party": "A", "paid": 999,
                                                       "lines": [{"item": "x", "qty": 1, "rate": 10}]}))

    def test_voice_says_numbers_in_urdu_words(self):
        from pakka import voice
        self.assertEqual(voice.speakable("Total Rs 1,85,000 due 2026-12-23"),
                         "Total ek lakh pachaasi hazaar rupay due teyees December")


class ConfirmGate(unittest.TestCase):
    def test_only_plain_yes_saves(self):
        for y in ("haan", "Haan ji", "theek hai save karo", "ok", "sahi hai", "ji"):
            self.assertTrue(bot._is_plain_yes(y), y)
        for n in ("rehman ne 30k jama karwaye bank mein", "nahi", "haan lekin 12 bori thi", "", "cancel"):
            self.assertFalse(bot._is_plain_yes(n), n)

    def test_spoken_names_are_clean(self):
        self.assertEqual(bot._speak_name("M/S ATIF MEHMOOD SAB"), "Atif Mehmood Sab")
        self.assertEqual(bot._speak_name("Al-Noor Plastic (DEMO)"), "Al-Noor Plastic")
