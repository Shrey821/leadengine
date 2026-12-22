"""Exactly-once sending (10.4).

The outbox row (UNIQUE(flow_id, step_key)) is written BEFORE anything is sent, then claimed with a lease
(queued -> sending) in its own transaction, then the provider is called:

  success                    -> sent
  timeout / unknown result   -> send_unknown   (never resent automatically; see reconcile_unknown)
  a crash while 'sending'    -> send_unknown   (the expired lease is found on the next run)
  service unavailable        -> back to queued with not_before = retry_at, attempts NOT counted, and the
                                batch stops at once: no further provider calls this run (no retry storm)
  any other error            -> attempts + 1; at STEP_MAX_ATTEMPTS the row fails and a person is asked

The send-time checks (state unchanged, no new inbound, suppression, cap, window, pause, autopilot scope,
draft age) are supplied by the engine as `checks(row) -> (ok, reason[, retry_at])`, so this module stays
generic. A failed check with a retry_at (a temporary block such as the send window) puts the row back in
the queue; without one the row is dropped (it never left this machine, so the step may be drafted again)."""
from __future__ import annotations

import hashlib
from datetime import timedelta

from .. import db
from . import clock, config

LEASE_SECONDS = 120
BATCH_LIMIT = 20


class SendUnknown(Exception):
    """A sender may raise this when it cannot tell whether the provider accepted the message."""


def _service_unavailable():
    try:
        from .resilience import ServiceUnavailable
        return ServiceUnavailable
    except Exception:                               # resilience not built yet: nothing matches
        class _Never(Exception):
            pass
        return _Never


def _is_timeout(exc: BaseException) -> bool:
    """True when the request may have reached the provider (read/write timeout, unknown result).
    Connect errors and connect timeouts mean nothing was sent."""
    seen = set()
    e = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, SendUnknown):
            return True
        name = type(e).__name__
        if "Connect" not in name and (isinstance(e, TimeoutError) or "Timeout" in name):
            return True
        e = e.__cause__ or e.__context__
    return False


def _tx():
    c = db.connect()
    c.isolation_level = None
    return c


def message_id_for(flow_id: str, step_key: str, domain: str = "leadengine.local") -> str:
    """A deterministic Message-ID per step, set before sending so an unknown result can be looked up."""
    h = hashlib.sha256(f"{flow_id}|{step_key}".encode()).hexdigest()[:24]
    return f"<{h}.{flow_id.lower()}@{domain}>"


def enqueue(flow_id: str, step_key: str, kind: str, draft_id, not_before=None, *, rfc_message_id=None) -> int | None:
    """Write the row first. Returns None when this step already has a row (a duplicate can never send)."""
    now = clock.now_iso()
    with db.connect() as c:
        cur = c.execute("INSERT OR IGNORE INTO outbox(flow_id,step_key,kind,draft_id,status,rfc_message_id,not_before,"
                        "created_at,updated_at) VALUES (?,?,?,?,'queued',?,?,?,?)",
                        (flow_id, step_key, kind, draft_id, rfc_message_id, not_before, now, now))
        return cur.lastrowid if cur.rowcount == 1 else None


def get(row_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
    return dict(r) if r else None


def rows_for(flow_id: str) -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM outbox WHERE flow_id=? ORDER BY id", (flow_id,))]


def cancel(flow_id: str) -> int:
    """The `cancel_outbox` effect: drop rows that have not started sending. Sent/sending rows are kept."""
    with db.connect() as c:
        return c.execute("DELETE FROM outbox WHERE flow_id=? AND status='queued'", (flow_id,)).rowcount


def _update(row_id: int, **cols) -> None:
    cols["updated_at"] = clock.now_iso()
    sets = ", ".join(f"{k}=?" for k in cols)
    with db.connect() as c:
        c.execute(f"UPDATE outbox SET {sets} WHERE id=?", (*cols.values(), row_id))


def sweep_stuck() -> int:
    """Rows left in 'sending' after their lease expired (a crash mid-send): the result is unknown."""
    now = clock.now_iso()
    with db.connect() as c:
        return c.execute("UPDATE outbox SET status='send_unknown', last_error=COALESCE(last_error,'') || "
                         "'lease expired while sending', lease_until=NULL, updated_at=? "
                         "WHERE status='sending' AND (lease_until IS NULL OR lease_until<?)", (now, now)).rowcount


def _claim(limit: int) -> list[dict]:
    """Claim queued rows that are due: queued -> sending with a lease, in one transaction."""
    now = clock.now()
    now_s = clock.iso(now)
    until = clock.iso(now + timedelta(seconds=LEASE_SECONDS))
    c = _tx()
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("SELECT * FROM outbox WHERE status='queued' AND (not_before IS NULL OR not_before<=?) "
                         "ORDER BY id LIMIT ?", (now_s, limit)).fetchall()
        out = []
        for r in rows:
            cur = c.execute("UPDATE outbox SET status='sending', lease_until=?, updated_at=? WHERE id=? AND "
                            "status='queued'", (until, now_s, r["id"]))
            if cur.rowcount == 1:
                d = dict(r)
                d["status"], d["lease_until"] = "sending", until
                out.append(d)
        c.execute("COMMIT")
        return out
    except BaseException:
        c.execute("ROLLBACK")
        raise
    finally:
        c.close()


def _result_ids(res) -> tuple[str | None, str | None, str | None]:
    if res is None:
        return None, None, None
    if isinstance(res, dict):
        return (res.get("message_id") or res.get("provider_message_id"), res.get("rfc_message_id"),
                res.get("thread_id") or res.get("provider_thread_id"))
    return (getattr(res, "message_id", None) or getattr(res, "provider_message_id", None),
            getattr(res, "rfc_message_id", None),
            getattr(res, "thread_id", None) or getattr(res, "provider_thread_id", None))


def _call_sender(sender, row):
    fn = getattr(sender, "send_row", None) or sender
    return fn(row)


def send_due(sender, *, checks, limit: int = BATCH_LIMIT) -> list[dict]:
    """Send the queued rows that are due. `sender(row)` (or `sender.send_row(row)`) sends one row and returns
    a result with message_id (+ optional rfc_message_id, thread_id). Returns one result dict per row touched."""
    ServiceUnavailable = _service_unavailable()
    sweep_stuck()
    results = []
    rows = _claim(limit)
    for i, row in enumerate(rows):
        base = {"id": row["id"], "flow_id": row["flow_id"], "step_key": row["step_key"], "kind": row["kind"],
                "draft_id": row["draft_id"]}
        try:
            verdict = checks(row)
        except Exception as e:                       # a broken check never sends
            verdict = (False, f"check error: {type(e).__name__}", None)
        ok, reason = bool(verdict[0]), (verdict[1] if len(verdict) > 1 else "")
        retry_at = verdict[2] if len(verdict) > 2 else None
        if not ok:
            if retry_at:
                _update(row["id"], status="queued", lease_until=None, not_before=retry_at, last_error=f"blocked: {reason}")
                results.append({**base, "status": "deferred", "reason": reason, "retry_at": retry_at})
            else:
                with db.connect() as c:
                    c.execute("DELETE FROM outbox WHERE id=? AND status='sending'", (row["id"],))
                results.append({**base, "status": "blocked", "reason": reason})
            continue
        try:
            res = _call_sender(sender, row)
        except ServiceUnavailable as e:
            if _is_timeout(e):
                _update(row["id"], status="send_unknown", lease_until=None, last_error=f"unknown: {e}"[:300])
                results.append({**base, "status": "send_unknown", "error": str(e)[:300]})
                _release_rest(rows[i + 1:])
                break
            retry_at = getattr(e, "retry_at", None) or clock.iso(clock.now() + timedelta(
                seconds=config.BREAKER_BASE_COOLDOWN_S))
            if not isinstance(retry_at, str):
                retry_at = clock.iso(retry_at)
            _update(row["id"], status="queued", lease_until=None, not_before=retry_at,
                    last_error=f"service unavailable: {getattr(e, 'service', '')}"[:300])
            results.append({**base, "status": "deferred", "reason": "service unavailable", "retry_at": retry_at})
            _release_rest(rows[i + 1:])
            break
        except Exception as e:
            if _is_timeout(e):
                _update(row["id"], status="send_unknown", lease_until=None, last_error=f"unknown: {type(e).__name__}")
                results.append({**base, "status": "send_unknown", "error": type(e).__name__})
                continue
            attempts = int(row["attempts"] or 0) + 1
            err = f"{type(e).__name__}: {e}"[:300]
            if attempts >= config.STEP_MAX_ATTEMPTS:
                _update(row["id"], status="failed", lease_until=None, attempts=attempts, last_error=err)
                from . import flowstore
                flowstore.add_queue_item("step_failed", f"send failed: {row['step_key']}", flow_id=row["flow_id"],
                                         payload={"outbox_id": row["id"], "error": err})
                results.append({**base, "status": "failed", "error": err, "attempts": attempts})
            else:
                backoff = clock.iso(clock.now() + timedelta(seconds=60 * 2 ** attempts))
                _update(row["id"], status="queued", lease_until=None, attempts=attempts, last_error=err,
                        not_before=backoff)
                results.append({**base, "status": "retry", "error": err, "attempts": attempts, "retry_at": backoff})
            continue
        pmid, rfc, thread = _result_ids(res)
        _update(row["id"], status="sent", lease_until=None, provider_message_id=pmid,
                rfc_message_id=rfc or row.get("rfc_message_id"), last_error=None)
        results.append({**base, "status": "sent", "provider_message_id": pmid,
                        "rfc_message_id": rfc or row.get("rfc_message_id"), "provider_thread_id": thread})
    return results


def _release_rest(rows: list[dict]) -> None:
    """Claimed rows we decided not to try this run go straight back to the queue, untouched."""
    for r in rows:
        with db.connect() as c:
            c.execute("UPDATE outbox SET status='queued', lease_until=NULL, updated_at=? WHERE id=? AND status='sending'",
                      (clock.now_iso(), r["id"]))


def reconcile_unknown(sender) -> int:
    """Settle send_unknown rows by looking for the message in the provider's sent mail.
    `sender.find_sent(row)` returns a result (found -> sent), False (definitely not sent -> failed, a person
    decides whether to resend) or None (cannot tell yet -> unchanged). Returns the number of rows settled."""
    finder = getattr(sender, "find_sent", None)
    if finder is None:
        return 0
    ServiceUnavailable = _service_unavailable()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM outbox WHERE status='send_unknown' ORDER BY id")]
    settled = 0
    for row in rows:
        try:
            found = finder(row)
        except ServiceUnavailable:
            break                                  # provider down: stop, try again on a later run
        except Exception:
            continue
        if found is None:
            continue
        if found is False:
            _update(row["id"], status="failed", last_error="not found in provider sent mail")
            from . import flowstore
            flowstore.add_queue_item("step_failed", f"send result unknown, not in sent mail: {row['step_key']}",
                                     flow_id=row["flow_id"], payload={"outbox_id": row["id"]})
        else:
            pmid, rfc, _thread = _result_ids(found)
            _update(row["id"], status="sent", provider_message_id=pmid or row.get("provider_message_id"),
                    rfc_message_id=rfc or row.get("rfc_message_id"), last_error=None)
        settled += 1
    return settled


def counts_since(since_iso: str) -> dict:
    with db.connect() as c:
        rows = c.execute("SELECT status, COUNT(*) FROM outbox WHERE updated_at>=? GROUP BY status", (since_iso,)).fetchall()
    return {r[0]: r[1] for r in rows}
