"""The common sender interface. Every provider implements send(); outcome checks are optional."""
from __future__ import annotations

from dataclasses import dataclass, field


class SendError(RuntimeError):
    """The provider refused or failed. The message must never contain a key or token."""


@dataclass
class SendResult:
    message_id: str
    thread_id: str | None = None
    real: bool = True          # False for dryrun / fake: nothing left this machine


@dataclass
class Outcome:
    message_id: str
    outcome: str               # delivered | bounced | replied | complained
    at: str | None = None
    detail: dict = field(default_factory=dict)


class Sender:
    name = "base"
    real = True                # does this sender deliver real email?

    def ready(self) -> tuple[bool, str]:
        """(usable now?, human-readable reason if not). Must not make network calls that cost money."""
        return True, ""

    def send(self, to: str, subject: str, body: str, reply_to: str | None = None,
             headers: dict | None = None) -> SendResult:
        raise NotImplementedError

    def check_outcomes(self, sends: list[dict]) -> list[Outcome]:
        """Look for replies / bounces for these email_sends rows. Default: nothing to report."""
        return []
