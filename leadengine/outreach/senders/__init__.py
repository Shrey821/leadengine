"""Choose the email sender.

EMAIL_PROVIDER=dryrun (default) records the email and sends nothing.
In demo mode the fake sender is always used, whatever EMAIL_PROVIDER says, so the sandbox
can never send a real email."""
from __future__ import annotations

import hashlib
import itertools

from ... import config
from .. import settings
from .base import Outcome, Sender, SendError, SendResult

__all__ = ["get_sender", "Sender", "SendResult", "SendError", "Outcome", "provider_name"]


class DryRunSender(Sender):
    """Writes the email to the database (the caller does that) and sends nothing."""
    name = "dryrun"
    real = False

    def send(self, to, subject, body, reply_to=None, headers=None) -> SendResult:
        h = hashlib.sha1(f"{to}|{subject}|{body}".encode()).hexdigest()[:16]
        return SendResult(message_id=f"dryrun-{h}", real=False)


class FakeSender(Sender):
    """Demo / tests: pretends to send and can report scripted outcomes. Never touches the network."""
    name = "fake"
    real = False
    _ids = itertools.count(1)

    def __init__(self):
        self.sent: list[dict] = []
        self.outcomes: dict[str, str] = {}   # message_id -> outcome to report on the next check

    def send(self, to, subject, body, reply_to=None, headers=None) -> SendResult:
        mid = f"fake-{next(self._ids)}"
        self.sent.append({"id": mid, "to": to, "subject": subject, "body": body, "reply_to": reply_to,
                          "headers": headers or {}})
        return SendResult(message_id=mid, thread_id=f"thread-{mid}", real=False)

    def check_outcomes(self, sends):
        out = []
        for s in sends:
            o = self.outcomes.pop(s.get("provider_message_id") or "", None)
            if o:
                out.append(Outcome(s["provider_message_id"], o))
        return out


_fake: FakeSender | None = None


def fake() -> FakeSender:
    global _fake
    if _fake is None:
        _fake = FakeSender()
    return _fake


def _dummy() -> bool:
    """Dummy data never reaches a prospect: it sends for real only while the demo redirect is set
    (then every email lands in your own inbox), otherwise it is a dry run."""
    from ... import dataset
    return dataset.is_dummy() and not settings.DEMO_REDIRECT_TO


def provider_name() -> str:
    if config.DEMO:
        return "fake"
    return "dryrun" if _dummy() else settings.EMAIL_PROVIDER   # dummy data: dry run unless redirected


def get_sender() -> Sender:
    if config.DEMO:
        return fake()
    if _dummy():
        return DryRunSender()
    p = settings.EMAIL_PROVIDER
    if p == "gmail":
        from .gmail import GmailSender
        return GmailSender()
    if p == "resend":
        from .resend import ResendSender
        return ResendSender()
    return DryRunSender()
