"""Urgent alerts by email (C27: URGENT_NOTIFY=dashboard,email).

Every engine pass collects the urgent person-queue items that haven't been emailed yet and sends ONE email to
ALERT_EMAIL listing them (a lead wrote just before a call, an unknown sender, a booked-call change to approve...).
Built not to spam and not to retry in a loop:
  * one email per pass at most, and at most ALERT_MAX_PER_HOUR per hour; anything left waits for the next pass;
  * Gmail paused (offline, needs reconnect)  -> nothing is attempted; the items wait, no attempt is counted;
  * any other error -> counted on the item; after ALERT_MAX_ATTEMPTS the item stays on the dashboard only.
The dashboard banner is always there; the email is an extra."""
from __future__ import annotations

import json
import logging
import os

from .. import db
from . import clock, config

log = logging.getLogger("leadengine.flow.alerts")

ALERT_EMAIL = (os.getenv("ALERT_EMAIL") or os.getenv("DEMO_REDIRECT_TO") or "").strip()
ALERT_MAX_PER_HOUR = int(os.getenv("ALERT_MAX_PER_HOUR", "6") or 6)
ALERT_MAX_ATTEMPTS = int(os.getenv("ALERT_MAX_ATTEMPTS", "3") or 3)
DASHBOARD_URL = (os.getenv("DASHBOARD_URL") or "http://127.0.0.1:8000").rstrip("/")


def enabled() -> bool:
    return "email" in config.URGENT_NOTIFY.lower() and bool(ALERT_EMAIL)


def _pending() -> list[dict]:
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT q.*, f.state_json FROM queue_items q LEFT JOIN flow_state f ON f.flow_id = q.flow_id "
            "WHERE q.urgent = 1 AND q.resolved_at IS NULL ORDER BY q.id")]
    out = []
    for r in rows:
        p = json.loads(r.get("payload_json") or "{}")
        if p.get("alert_sent_at") or (p.get("alert_attempts") or 0) >= ALERT_MAX_ATTEMPTS:
            continue
        r["payload"] = p
        out.append(r)
    return out


def _sent_last_hour() -> int:
    since = clock.iso(clock.now() - __import__("datetime").timedelta(hours=1))
    with db.connect() as c:
        rows = c.execute("SELECT payload_json FROM queue_items WHERE urgent = 1 AND payload_json LIKE '%alert_sent_at%'")
        return len({json.loads(r[0]).get("alert_batch") for r in rows
                    if (json.loads(r[0]).get("alert_sent_at") or "") >= since})


def _mark(items: list[dict], **fields) -> None:
    with db.connect() as c:
        for it in items:
            p = dict(it["payload"])
            for k, v in fields.items():
                p[k] = (p.get(k) or 0) + 1 if v == "+1" else v
            c.execute("UPDATE queue_items SET payload_json=? WHERE id=?", (json.dumps(p), it["id"]))


def _line(it: dict) -> str:
    who = ""
    if it.get("state_json"):
        st = json.loads(it["state_json"])
        w = st.get("who") or {}
        who = f"{w.get('name') or 'lead'}"
        call = (st.get("book") or {}).get("start")
        if call:
            who += f", call at {call.replace('T', ' ')[:16]} UTC"
    return f"- {it['kind']}: {it.get('reason') or ''}" + (f" ({who})" if who else "") + \
           (f"\n  {DASHBOARD_URL}/#flow/{it['flow_id']}" if it.get("flow_id") else "")


def compose(items: list[dict]) -> tuple[str, str]:
    subject = f"[Lead engine] {len(items)} urgent item{'s' if len(items) != 1 else ''} need you"
    body = ("These need a person now. Nothing has been sent to the lead about them automatically.\n\n"
            + "\n".join(_line(i) for i in items)
            + f"\n\nOpen the dashboard: {DASHBOARD_URL}\n(Automatic alert from the Sprinto lead engine.)")
    return subject, body


def send_due(sender) -> dict:
    """Called once per engine pass. Returns {"sent": n_items, "skipped": reason|None}."""
    if not enabled():
        return {"sent": 0, "skipped": "disabled"}
    items = _pending()
    if not items:
        return {"sent": 0, "skipped": None}
    if _sent_last_hour() >= ALERT_MAX_PER_HOUR:
        return {"sent": 0, "skipped": "hourly alert limit"}
    from . import resilience
    ok, why = resilience.available("gmail_send")
    if not ok:                                   # offline / needs reconnect: wait, don't count an attempt
        return {"sent": 0, "skipped": f"gmail paused: {why}"}
    subject, body = compose(items)
    try:
        resilience.call("gmail_send", sender.send, ALERT_EMAIL, subject, body)
    except resilience.ServiceUnavailable as e:
        return {"sent": 0, "skipped": f"gmail paused: {e}"}
    except Exception as e:  # noqa: BLE001 - an alert must never break the engine
        _mark(items, alert_attempts="+1")
        log.warning("urgent alert email failed: %s", type(e).__name__)
        return {"sent": 0, "skipped": f"error: {type(e).__name__}"}
    now = clock.now_iso()
    _mark(items, alert_sent_at=now, alert_batch=now)
    return {"sent": len(items), "skipped": None}
