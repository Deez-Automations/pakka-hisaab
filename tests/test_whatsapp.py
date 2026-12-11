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
        bot._handle_message({"from": "929999999999", "id": "x", "type": "text", "text": {"body": "hi"}},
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
        self.assertIn("Saved. Maths correct.", txt)
        self.assertIn("Rs 282,200", txt)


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
