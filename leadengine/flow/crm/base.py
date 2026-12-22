"""CRM provider interface (section 8) and the stage list.

A provider keeps one record per company. `sync(payload, ids)` is the composite call sync.py uses: it
upserts the company, the contact (POC), the stage, a note with the last message and the dashboard link,
and returns the provider's ids, which sync.py stores in crm_links.crm_record_id (JSON), so the next
call updates instead of creating (idempotent upserts)."""
from __future__ import annotations

import hashlib
import json

STAGES = ["New lead", "Emailed", "Replied", "Conversing", "Interested", "Call booked",
          "Qualified, needs a person", "Closed, not interested", "Closed, no response", "Suppressed"]

# Flow state -> CRM stage. "Replied" is derived in sync.py (Emailed + an inbound message).
STATE_TO_STAGE = {
    "drafted": "New lead",
    "sent": "Emailed", "awaiting_reply": "Emailed", "follow_up_due": "Emailed",
    "conversing": "Conversing",
    "interested": "Interested", "slots_offered": "Interested", "slot_nudge_due": "Interested",
    "booked": "Call booked", "change_pending": "Call booked", "reschedule_offered": "Call booked",
    "call_held": "Call booked",
    "no_show": "Qualified, needs a person", "handed_to_human": "Qualified, needs a person",
    "closed_not_interested": "Closed, not interested", "closed_cancelled": "Closed, not interested",
    "closed_no_response": "Closed, no response", "closed_wrong_person": "Closed, no response",
    "suppressed": "Suppressed",
}


class CRMError(Exception):
    pass


class NotConfigured(CRMError):
    """The provider needs a token (env var) that is not set."""


def note_text(payload: dict) -> str:
    lm = payload.get("last_message") or {}
    lines = [f"Stage: {payload.get('stage')}  (flow {payload.get('flow_id')}, owner {payload.get('owner')})"]
    if payload.get("score") is not None:
        lines.append(f"Score {payload.get('score')} · {payload.get('tier') or ''}")
    if lm:
        lines.append(f"Last message ({lm.get('dir')}, {lm.get('at')}): {lm.get('summary') or ''}")
    if payload.get("call_time"):
        lines.append(f"Call: {payload['call_time']}")
    if payload.get("evidence_summary"):
        lines.append("Evidence: " + "; ".join(payload["evidence_summary"]))
    lines.append(f"Thread: {payload.get('thread_link')}")
    return "\n".join(lines)


def note_key(payload: dict) -> str:
    """A note is added only when the stage or the last message changed (no duplicate notes on retries)."""
    lm = payload.get("last_message") or {}
    raw = json.dumps([payload.get("stage"), lm.get("i"), lm.get("at"), payload.get("call_time")], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def run_external(fn, *args, **kw):
    """Every outside CRM call goes through flow.resilience (breaker, auth state, no retry storms).
    Before resilience exists (parallel build) the call runs directly; errors still propagate."""
    try:
        from .. import resilience
        call = resilience.call
    except (ImportError, AttributeError):
        return fn(*args, **kw)
    return call("crm", fn, *args, **kw)


def scrub(text: str, *secrets: str) -> str:
    """Remove tokens from an error string before it is logged or stored."""
    text = str(text)
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text[:500]


class CRMProvider:
    name = "base"

    def upsert_company(self, payload: dict, record_id: str | None = None) -> str:
        raise NotImplementedError

    def upsert_contact(self, payload: dict, company_record_id: str, record_id: str | None = None) -> str | None:
        raise NotImplementedError

    def set_stage(self, ids: dict, stage: str) -> dict:
        """Returns ids (a provider may create a deal here)."""
        raise NotImplementedError

    def add_note(self, ids: dict, text: str) -> None:
        raise NotImplementedError

    def link_thread(self, ids: dict, flow_id: str, url: str) -> None:
        raise NotImplementedError

    def sync(self, payload: dict, ids: dict | None = None) -> dict:
        ids = dict(ids or {})
        ids["company"] = self.upsert_company(payload, ids.get("company"))
        if payload.get("poc") and (payload["poc"].get("email") or payload["poc"].get("name")):
            ids["contact"] = self.upsert_contact(payload, ids["company"], ids.get("contact"))
        ids = self.set_stage(ids, payload["stage"]) or ids
        self.link_thread(ids, payload["flow_id"], payload.get("thread_link") or "")
        key = note_key(payload)
        if ids.get("note_key") != key:
            self.add_note(ids, note_text(payload))
            ids["note_key"] = key
        return ids
