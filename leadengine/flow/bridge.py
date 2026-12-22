"""Bridge from phase 2 (first emails) to the flow engine (phases 4-5).

`on_first_send` is called at the end of outreach.sending.send_draft once a first email went out. It creates
the lead's flow (or takes the active one), records the outbound message, commits a `sent` event with kind
first_touch and registers the flow keys (Message-ID if known, provider thread), so replies resolve.
It never raises: sending must not break because the flow could not be created.

In demo-redirect mode the email was delivered to DEMO_REDIRECT_TO, so replies come from that inbox: the
redirect address is added to who.known_senders (a recorded `add_sender` event, actor system)."""
from __future__ import annotations

import logging

from .. import db
from . import clock, flowstore

log = logging.getLogger("leadengine.flow")


def register_first_touch(company_id: int, contact_id: int | None, *, provider_message_id: str | None,
                         provider_thread_id: str | None = None, rfc_message_id: str | None = None,
                         subject: str = "", body: str = "", to_addr: str | None = None,
                         delivered_to: str | None = None, draft_id: int | None = None) -> str:
    """Create/get the flow and record the first email. Returns the flow id. Idempotent per provider message."""
    from . import engine
    engine.init()
    now = clock.now_iso()
    st = flowstore.create_flow(company_id, contact_id, at=now)
    fid = st["id"]
    with db.connect() as c:
        seen = provider_message_id and c.execute("SELECT 1 FROM messages WHERE provider_message_id=?",
                                                 (provider_message_id,)).fetchone()
    if seen:
        return fid
    mid = flowstore.add_message(fid, "out", kind="first_touch", provider_message_id=provider_message_id,
                                rfc_message_id=rfc_message_id, provider_thread_id=provider_thread_id,
                                to_addr=delivered_to or to_addr, subject=subject, body=body, at=now,
                                draft_id=draft_id)
    ev = {"type": "sent", "at": now, "actor": "agent",
          "data": {"kind": "first_touch", "msg_id": mid, "rfc_message_id": rfc_message_id,
                   "provider_thread_id": provider_thread_id, "summary": "first email"}}
    flowstore.step(fid, ev, keys=[("message_id", rfc_message_id), ("provider_thread", provider_thread_id)])
    extra = (delivered_to or "").strip().lower()
    if extra and "@" in extra and extra != (to_addr or "").strip().lower():
        cur = flowstore.load(fid) or {}
        if extra not in ((cur.get("who") or {}).get("known_senders") or []):
            flowstore.step(fid, {"type": "human", "at": now, "actor": "system",
                                 "data": {"action": "add_sender", "email": extra,
                                          "note": "demo redirect: replies come from this inbox"}})
    _sync_crm_soon(fid)
    return fid


def _sync_crm_soon(fid: str) -> None:
    """Put the lead in the CRM ("Emailed") right away, in the background so sending never waits on the CRM."""
    import threading

    def go():
        try:
            from .crm import sync
            sync.sync_flow(fid)
        except Exception as e:  # noqa: BLE001 - the CRM never blocks or breaks sending
            log.warning("crm sync after first send %s: %s", fid, type(e).__name__)
    from .crm import get_provider
    if get_provider().name == "local":   # instant, no network: run inline (tests, demo, temp DBs)
        go()
    else:
        threading.Thread(target=go, name="crm-first-send", daemon=True).start()


def on_first_send(draft: dict, result, pv: dict, log_fn=None) -> str | None:
    """Hook for sending.send_draft. `result` is the provider SendResult, `pv` the preview (to/delivered_to)."""
    try:
        return register_first_touch(
            draft["company_id"], draft.get("contact_id"), provider_message_id=getattr(result, "message_id", None),
            provider_thread_id=getattr(result, "thread_id", None), subject=pv.get("subject") or draft.get("subject"),
            body=pv.get("body") or draft.get("body") or "", to_addr=pv.get("to"),
            delivered_to=pv.get("delivered_to"), draft_id=draft.get("id"))
    except Exception as e:  # noqa: BLE001 - sending must never break because of the flow
        log.warning("flow bridge failed: %s", type(e).__name__)
        if log_fn:
            log_fn(f"    (flow not created: {type(e).__name__})")
        return None


def on_outcome(send: dict, outcome: str) -> None:
    """A bounce or complaint reported by the provider for a first email suppresses its flow."""
    if outcome not in ("bounced", "complained"):
        return
    try:
        fid = None
        with db.connect() as c:
            r = c.execute("SELECT flow_id FROM messages WHERE provider_message_id=?",
                          (send.get("provider_message_id"),)).fetchone()
            fid = r[0] if r else None
        if not fid:
            return
        from . import engine
        p = engine._Pass()
        engine._post(p, fid, {"type": "bounce" if outcome == "bounced" else "complaint", "at": clock.now_iso(),
                              "actor": "system", "data": {}})
    except Exception as e:  # noqa: BLE001
        log.warning("flow bridge outcome failed: %s", type(e).__name__)
