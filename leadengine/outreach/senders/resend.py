"""Resend sender (REST API via httpx) and the Resend webhook parser (Svix-signed).

The API key comes from settings.RESEND_API_KEY (.env) and is never printed, logged or
returned in an error message.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time

import httpx

from ... import fetch
from .. import settings
from .base import Outcome, Sender, SendError, SendResult

API_URL = "https://api.resend.com/emails"
TOLERANCE_SECONDS = 300

_EVENTS = {
    "email.delivered": "delivered",
    "email.bounced": "bounced",
    "email.complained": "complained",
}

_TOKENISH = re.compile(r"(re_[\w\-]+|whsec_[\w+/=\-]+|[A-Za-z0-9_\-./+=]{32,})")


def _clean(text: str) -> str:
    text = str(text or "")
    key = settings.RESEND_API_KEY
    if key:
        text = text.replace(key, "[redacted]")
    return _TOKENISH.sub("[redacted]", text)[:300]


class ResendSender(Sender):
    name = "resend"
    real = True

    def ready(self) -> tuple[bool, str]:
        missing = [n for n in ("RESEND_API_KEY", "RESEND_FROM") if not getattr(settings, n, "")]
        if missing:
            return False, (f"Resend not configured: set {' and '.join(missing)} in .env "
                           "(the from-domain must be verified in Resend with SPF and DKIM)")
        return True, ""

    def send(self, to, subject, body, reply_to=None, headers=None) -> SendResult:
        ok, why = self.ready()
        if not ok:
            raise SendError(why)
        payload = {
            "from": settings.RESEND_FROM,
            "to": [to],
            "subject": subject,
            "text": body,
            "headers": dict(headers or {}),
        }
        if reply_to:
            payload["reply_to"] = reply_to
        try:
            with httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), transport=fetch.transport()) as c:
                resp = c.post(API_URL, json=payload,
                              headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"})
        except httpx.HTTPError as e:
            raise SendError(f"Resend send failed: network error ({type(e).__name__})") from None
        if resp.status_code not in (200, 201, 202):
            try:
                msg = resp.json().get("message", "")
            except ValueError:
                msg = ""
            raise SendError(f"Resend send failed: HTTP {resp.status_code}" + (f": {_clean(msg)}" if msg else ""))
        try:
            mid = resp.json()["id"]
        except (ValueError, KeyError):
            raise SendError(f"Resend send failed: unexpected response (HTTP {resp.status_code})") from None
        return SendResult(message_id=mid, real=True)

    def check_outcomes(self, sends):
        return []   # Resend reports delivery / bounce / complaint by webhook: see parse_webhook()


def _verify(raw_body: bytes, headers: dict) -> None:
    secret = settings.RESEND_WEBHOOK_SECRET
    if not secret:
        raise ValueError("RESEND_WEBHOOK_SECRET not set")
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    sid, ts, sigs = h.get("svix-id"), h.get("svix-timestamp"), h.get("svix-signature")
    if not (sid and ts and sigs):
        raise ValueError("bad signature")
    try:
        if abs(time.time() - int(ts)) > TOLERANCE_SECONDS:
            raise ValueError("bad signature")
        key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
        content = f"{sid}.{ts}.{raw_body.decode('utf-8')}".encode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError("bad signature") from None
    expected = base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()
    for part in sigs.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig.encode(), expected.encode()):
            return
    raise ValueError("bad signature")


def parse_webhook(raw_body: bytes, headers: dict) -> Outcome | None:
    """Verify a Resend (Svix) webhook and map it to an Outcome. ValueError if unsigned / bad."""
    _verify(raw_body, headers)
    try:
        event = json.loads(raw_body)
    except ValueError:
        raise ValueError("bad payload") from None
    outcome = _EVENTS.get(event.get("type", ""))
    data = event.get("data") or {}
    if not outcome or not data.get("email_id"):
        return None
    detail = {"type": event["type"]}
    if outcome == "bounced" and isinstance(data.get("bounce"), dict):
        detail["bounce"] = {k: data["bounce"].get(k) for k in ("type", "subType", "message") if k in data["bounce"]}
    return Outcome(message_id=data["email_id"], outcome=outcome, at=event.get("created_at"), detail=detail)
