"""Tests for the Gmail and Resend senders. No real network: every httpx client goes through
a MockTransport installed by patching leadengine.fetch.transport.

Run:  python -m unittest tests.test_senders -v
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import shutil
import tempfile
import time
import unittest
from email import message_from_bytes
from email import policy
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from leadengine import fetch
from leadengine.outreach import settings
from leadengine.outreach.senders import gmail, resend
from leadengine.outreach.senders.base import SendError

FAKE_KEY = "re_SUPERSECRETkey_1234567890"
FAKE_CLIENT_SECRET = "GOCSPX-clientsecretvalue"
FAKE_REFRESH = "1//refresh-token-value-abcdef"
FAKE_ACCESS = "ya29.access-token-value"

_SETTINGS = ["GMAIL_CLIENT_SECRET_FILE", "GMAIL_TOKEN_FILE", "SENDER_EMAIL", "SENDER_NAME",
             "RESEND_API_KEY", "RESEND_FROM", "RESEND_WEBHOOK_SECRET"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = {n: getattr(settings, n) for n in _SETTINGS}
        self.saved_transport = fetch.transport
        self.requests: list[httpx.Request] = []
        self.handler = lambda req: httpx.Response(500)

        def handle(req):
            self.requests.append(req)
            return self.handler(req)

        fetch.transport = lambda: httpx.MockTransport(handle)
        settings.GMAIL_CLIENT_SECRET_FILE = self.tmp / "client_secret.json"
        settings.GMAIL_TOKEN_FILE = self.tmp / "token.json"
        settings.SENDER_EMAIL = ""
        settings.SENDER_NAME = "Test Sender"
        settings.RESEND_API_KEY = ""
        settings.RESEND_FROM = ""
        settings.RESEND_WEBHOOK_SECRET = ""
        gmail._reset_cache()

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(settings, n, v)
        fetch.transport = self.saved_transport
        gmail._reset_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)


# --- Resend --------------------------------------------------------------------------------

class ResendTests(Base):
    def setUp(self):
        super().setUp()
        settings.RESEND_API_KEY = FAKE_KEY
        settings.RESEND_FROM = "Test <me@example.com>"

    def test_send_builds_request_and_returns_id(self):
        self.handler = lambda req: httpx.Response(200, json={"id": "abc-123"})
        res = resend.ResendSender().send("to@x.com", "Hi", "Body", reply_to="r@example.com",
                                         headers={"List-Unsubscribe": "<mailto:u@example.com>"})
        self.assertEqual(res.message_id, "abc-123")
        self.assertTrue(res.real)
        req = self.requests[0]
        self.assertEqual(str(req.url), "https://api.resend.com/emails")
        self.assertEqual(req.headers["authorization"], f"Bearer {FAKE_KEY}")
        body = json.loads(req.content)
        self.assertEqual(body, {"from": "Test <me@example.com>", "to": ["to@x.com"], "subject": "Hi",
                                "text": "Body", "reply_to": "r@example.com",
                                "headers": {"List-Unsubscribe": "<mailto:u@example.com>"}})

    def test_error_does_not_leak_key(self):
        self.handler = lambda req: httpx.Response(
            401, json={"statusCode": 401, "name": "validation_error", "message": f"API key {FAKE_KEY} is invalid"})
        with self.assertRaises(SendError) as cm:
            resend.ResendSender().send("to@x.com", "Hi", "Body")
        msg = str(cm.exception)
        self.assertIn("401", msg)
        self.assertNotIn(FAKE_KEY, msg)
        self.assertNotIn("SUPERSECRET", msg)

    def test_ready(self):
        self.assertEqual(resend.ResendSender().ready(), (True, ""))
        settings.RESEND_API_KEY = ""
        ok, why = resend.ResendSender().ready()
        self.assertFalse(ok)
        self.assertIn("RESEND_API_KEY", why)

    def test_check_outcomes_empty(self):
        self.assertEqual(resend.ResendSender().check_outcomes([{"provider_message_id": "x"}]), [])


class WebhookTests(Base):
    SECRET_BYTES = b"0123456789abcdef0123456789abcdef"

    def setUp(self):
        super().setUp()
        settings.RESEND_WEBHOOK_SECRET = "whsec_" + base64.b64encode(self.SECRET_BYTES).decode()
        self.body = json.dumps({"type": "email.bounced", "created_at": "2026-12-18T10:00:00Z",
                                "data": {"email_id": "em_1", "bounce": {"type": "Permanent"}}}).encode()

    def sign(self, body, ts=None, sid="msg_1"):
        ts = str(int(time.time()) if ts is None else ts)
        sig = base64.b64encode(hmac.new(self.SECRET_BYTES, f"{sid}.{ts}.{body.decode()}".encode(),
                                        hashlib.sha256).digest()).decode()
        return {"Svix-Id": sid, "Svix-Timestamp": ts, "Svix-Signature": f"v1,bogus v1,{sig}"}

    def test_accepts_signed(self):
        o = resend.parse_webhook(self.body, self.sign(self.body))
        self.assertEqual((o.message_id, o.outcome, o.at), ("em_1", "bounced", "2026-12-18T10:00:00Z"))

    def test_delivered_and_unknown(self):
        b = json.dumps({"type": "email.delivered", "data": {"email_id": "em_2"}}).encode()
        self.assertEqual(resend.parse_webhook(b, self.sign(b)).outcome, "delivered")
        b = json.dumps({"type": "email.opened", "data": {"email_id": "em_2"}}).encode()
        self.assertIsNone(resend.parse_webhook(b, self.sign(b)))

    def test_rejects_bad_signature(self):
        h = self.sign(self.body)
        h["Svix-Signature"] = "v1," + base64.b64encode(b"x" * 32).decode()
        with self.assertRaisesRegex(ValueError, "bad signature"):
            resend.parse_webhook(self.body, h)
        with self.assertRaisesRegex(ValueError, "bad signature"):   # tampered body
            resend.parse_webhook(self.body + b" ", self.sign(self.body))

    def test_rejects_stale_timestamp(self):
        with self.assertRaisesRegex(ValueError, "bad signature"):
            resend.parse_webhook(self.body, self.sign(self.body, ts=int(time.time()) - 600))

    def test_rejects_without_secret(self):
        h = self.sign(self.body)
        settings.RESEND_WEBHOOK_SECRET = ""
        with self.assertRaisesRegex(ValueError, "RESEND_WEBHOOK_SECRET not set"):
            resend.parse_webhook(self.body, h)


# --- Gmail ---------------------------------------------------------------------------------

class GmailTests(Base):
    OWN = "me@example.com"

    def write_files(self):
        settings.GMAIL_CLIENT_SECRET_FILE.write_text(json.dumps({"installed": {
            "client_id": "cid.apps.googleusercontent.com", "client_secret": FAKE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token"}}))
        settings.GMAIL_TOKEN_FILE.write_text(json.dumps({
            "refresh_token": FAKE_REFRESH, "email": self.OWN, "scopes": gmail.SCOPES,
            "created_at": "2026-12-01T00:00:00+00:00"}))

    def token_ok(self, req):
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": FAKE_ACCESS, "expires_in": 3599})
        return None

    def test_ready_false_without_files(self):
        ok, why = gmail.GmailSender().ready()
        self.assertFalse(ok)
        self.assertIn("client secret", why)
        settings.GMAIL_CLIENT_SECRET_FILE.write_text("{}")
        ok, why = gmail.GmailSender().ready()
        self.assertFalse(ok)
        self.assertIn("gmail-auth", why)
        self.assertEqual(self.requests, [])

    def test_send_builds_raw_message(self):
        self.write_files()

        def handler(req):
            r = self.token_ok(req)
            if r:
                form = parse_qs(req.content.decode())
                self.assertEqual(form["grant_type"], ["refresh_token"])
                return r
            self.assertEqual(req.url.path, "/gmail/v1/users/me/messages/send")
            self.assertEqual(req.headers["authorization"], f"Bearer {FAKE_ACCESS}")
            return httpx.Response(200, json={"id": "g-1", "threadId": "t-1"})
        self.handler = handler

        res = gmail.GmailSender().send("lead@acme.com", "Quick question", "Hello there",
                                       reply_to="reply@example.com",
                                       headers={"List-Unsubscribe": "<mailto:me@example.com?subject=unsubscribe>"})
        self.assertEqual((res.message_id, res.thread_id, res.real), ("g-1", "t-1", True))
        raw = json.loads(self.requests[-1].content)["raw"]
        self.assertNotIn("=", raw)
        msg = message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), policy=policy.default)
        self.assertEqual(msg["To"], "lead@acme.com")
        self.assertEqual(msg["Subject"], "Quick question")
        self.assertEqual(msg["From"], f"Test Sender <{self.OWN}>")
        self.assertEqual(msg["Reply-To"], "reply@example.com")
        self.assertEqual(msg["List-Unsubscribe"], "<mailto:me@example.com?subject=unsubscribe>")
        self.assertTrue(msg["Message-ID"])
        self.assertIn("Hello there", msg.get_content())

        # access token is cached: a second send does not refresh again
        n_token = sum(1 for r in self.requests if r.url.host == "oauth2.googleapis.com")
        gmail.GmailSender().send("lead@acme.com", "Again", "Body")
        self.assertEqual(n_token, sum(1 for r in self.requests if r.url.host == "oauth2.googleapis.com"))

    def test_invalid_grant_gives_reauth_hint(self):
        self.write_files()
        self.handler = lambda req: httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
        with self.assertRaises(SendError) as cm:
            gmail.GmailSender().send("lead@acme.com", "S", "B")
        msg = str(cm.exception)
        self.assertIn("gmail-auth", msg)
        for secret in (FAKE_REFRESH, FAKE_ACCESS, FAKE_CLIENT_SECRET):
            self.assertNotIn(secret, msg)

    def test_send_http_error_no_token(self):
        self.write_files()

        def handler(req):
            return self.token_ok(req) or httpx.Response(
                403, json={"error": {"code": 403, "message": "Insufficient Permission"}})
        self.handler = handler
        with self.assertRaises(SendError) as cm:
            gmail.GmailSender().send("lead@acme.com", "S", "B")
        self.assertIn("403", str(cm.exception))
        self.assertIn("Insufficient Permission", str(cm.exception))
        self.assertNotIn(FAKE_ACCESS, str(cm.exception))

    def test_check_outcomes_reply_and_bounce(self):
        self.write_files()

        def hdrs(**kw):
            return {"headers": [{"name": k.replace("_", "-"), "value": v} for k, v in kw.items()]}

        def handler(req):
            r = self.token_ok(req)
            if r:
                return r
            p = req.url.path
            if p.endswith("/threads/t-reply"):
                return httpx.Response(200, json={"messages": [
                    {"id": "m1", "payload": hdrs(From=f"Me <{self.OWN}>")},
                    {"id": "m2", "internalDate": "1766052000000", "payload": hdrs(From="Lead <lead@acme.com>")}]})
            if p.endswith("/threads/t-quiet") or p.endswith("/threads/t-bounce"):
                return httpx.Response(200, json={"messages": [
                    {"id": "m3", "payload": hdrs(From=f"Me <{self.OWN}>")},
                    {"id": "m4", "payload": hdrs(From="Mail Delivery Subsystem <mailer-daemon@googlemail.com>")}]})
            if p.endswith("/users/me/messages"):
                self.assertIn("mailer-daemon", req.url.params["q"])
                return httpx.Response(200, json={"messages": [{"id": "b1"}]})
            if p.endswith("/messages/b1"):
                return httpx.Response(200, json={"id": "b1", "snippet": "Address not found",
                                                 "payload": hdrs(X_Failed_Recipients="gone@dead.com")})
            return httpx.Response(404)
        self.handler = handler

        sends = [
            {"provider_message_id": "g-r", "thread_id": "t-reply", "to_email": "lead@acme.com", "outcome": "sent"},
            {"provider_message_id": "g-q", "thread_id": "t-quiet", "to_email": "ok@fine.com", "outcome": "sent"},
            {"provider_message_id": "g-b", "thread_id": "t-bounce", "to_email": "Gone@dead.com", "outcome": "sent"},
            {"provider_message_id": "g-old", "thread_id": "t-reply", "to_email": "x@y.com", "outcome": "replied"},
        ]
        outs = {o.message_id: o.outcome for o in gmail.GmailSender().check_outcomes(sends)}
        self.assertEqual(outs, {"g-r": "replied", "g-b": "bounced"})

    def test_check_outcomes_network_error_never_raises(self):
        self.write_files()

        def handler(req):
            raise httpx.ConnectError("down")
        self.handler = handler
        sends = [{"provider_message_id": "g", "thread_id": "t", "to_email": "a@b.com", "outcome": "sent"}]
        self.assertEqual(gmail.GmailSender().check_outcomes(sends), [])


if __name__ == "__main__":
    unittest.main()
