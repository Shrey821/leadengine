"""Persistence for flow state objects (section 2A rules 2-3, 10.5 leases).

`commit` is the only writer of flow_state: ONE SQLite transaction (BEGIN IMMEDIATE) that checks the
revision, appends the thread_events row (seq = new rev), writes the snapshot and the threads copy, and
inserts outbox rows and flow keys. A stale revision raises StaleRevision and nothing is written.

The event log is the truth: seq 0 is a 'created' event whose payload is the initial state, so
`rebuild` can replay the whole flow through `state.apply`."""
from __future__ import annotations

import json
from datetime import timedelta

from .. import db
from . import clock, ids, state as S


class StaleRevision(Exception):
    """Someone else wrote the flow since it was loaded. Reload and retry."""


class FlowNotFound(KeyError):
    pass


STEP_RETRIES = 3

_MSG_COLS = ("kind", "provider_message_id", "rfc_message_id", "in_reply_to", "references_hdr",
             "provider_thread_id", "from_addr", "to_addr", "subject", "body", "body_clean", "at", "draft_id",
             "classified_intent", "confidence", "model", "raw_headers_json")


def _j(v) -> str:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def _tx():
    """A connection in manual-transaction mode; the caller runs BEGIN IMMEDIATE ... COMMIT/ROLLBACK."""
    c = db.connect()
    c.isolation_level = None
    return c


# --- create / load ---------------------------------------------------------------------------------------
def _company_contact(company_id, contact_id) -> tuple[dict, dict]:
    with db.connect() as c:
        co = c.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
        ct = c.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone() if contact_id else None
    return (dict(co) if co else {"id": company_id}), (dict(ct) if ct else {"id": contact_id})


def create_flow(company_id, contact_id, *, at=None, tz=None, tz_src=None) -> dict:
    """Create the flow for a company+contact, or return the active one if it already exists."""
    existing = get_active(company_id, contact_id)
    if existing:
        return existing
    at = at or clock.now_iso()
    co, ct = _company_contact(company_id, contact_id)
    fid = ids.new_flow_id()
    st = S.new_state(fid, co, ct, tz=tz, tz_src=tz_src, at=at)
    now = clock.now_iso()
    c = _tx()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO flow_state(flow_id,company_id,contact_id,rev,state_json,state_hash,active,created_at,"
                  "updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
                  (fid, company_id, contact_id, 0, _j(st), S.state_hash(st), now, now))
        c.execute("INSERT INTO thread_events(flow_id,seq,at,event_type,from_state,to_state,reason,actor,payload_json)"
                  " VALUES (?,?,?,?,?,?,?,?,?)", (fid, 0, at, "created", None, "drafted", "flow created", "system",
                                                   _j({"state": st})))
        _write_thread(c, st, company_id, contact_id, now)
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        c.close()
        again = get_active(company_id, contact_id)      # lost a race to another creator
        if again:
            return again
        raise
    c.close()
    return st


def load(flow_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT state_json FROM flow_state WHERE flow_id=?", (flow_id,)).fetchone()
    return json.loads(r[0]) if r else None


def get_active(company_id, contact_id) -> dict | None:
    with db.connect() as c:
        if contact_id is None:
            r = c.execute("SELECT state_json FROM flow_state WHERE company_id=? AND contact_id IS NULL AND active=1",
                          (company_id,)).fetchone()
        else:
            r = c.execute("SELECT state_json FROM flow_state WHERE company_id=? AND contact_id=? AND active=1",
                          (company_id, contact_id)).fetchone()
    return json.loads(r[0]) if r else None


def open_flows() -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT state_json FROM flow_state WHERE active=1 ORDER BY created_at").fetchall()
    return [json.loads(r[0]) for r in rows]


def due_flows(now_iso: str | None = None) -> list[str]:
    """Flows whose next timer is due, oldest first. Leased flows are skipped (someone is working on them)."""
    now_iso = now_iso or clock.now_iso()
    with db.connect() as c:
        rows = c.execute(
            "SELECT t.flow_id FROM threads t JOIN flow_state f ON f.flow_id=t.flow_id "
            "WHERE f.active=1 AND t.next_action_at IS NOT NULL AND t.next_action_at<=? "
            "AND (f.lease_until IS NULL OR f.lease_until<?) ORDER BY t.next_action_at, t.id",
            (now_iso, now_iso)).fetchall()
    return [r[0] for r in rows]


# --- the single writer -------------------------------------------------------------------------------------
def _write_thread(c, st: dict, company_id, contact_id, now: str) -> None:
    n = st["n"]
    t = st["st"]
    last_in_intent = next((r[3] for r in reversed(st["msgs"]["rows"]) if r[1] == "in"), None)
    c.execute(
        "INSERT INTO threads(flow_id,company_id,contact_id,state,owner,followups_sent,agent_replies,slot_nudges,"
        "reschedule_rounds,booked_changes,next_action_at,next_action,last_inbound_at,last_outbound_at,intent_last,"
        "urgent,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(flow_id) DO UPDATE SET state=excluded.state, owner=excluded.owner, "
        "followups_sent=excluded.followups_sent, agent_replies=excluded.agent_replies, "
        "slot_nudges=excluded.slot_nudges, reschedule_rounds=excluded.reschedule_rounds, "
        "booked_changes=excluded.booked_changes, next_action_at=excluded.next_action_at, "
        "next_action=excluded.next_action, last_inbound_at=excluded.last_inbound_at, "
        "last_outbound_at=excluded.last_outbound_at, intent_last=COALESCE(excluded.intent_last, threads.intent_last), "
        "urgent=excluded.urgent, updated_at=excluded.updated_at",
        (st["id"], company_id, contact_id, t["state"], t["owner"], n["fu"][0], n["rep"][0], n["nudge"][0],
         n["resch"][0], n["chg"][0], t.get("next_at"), t.get("next_act"), t.get("last_in"), t.get("last_out"),
         last_in_intent, 1 if t.get("urgent") else 0, now, now))


def commit(flow_id: str, expected_rev: int, event: dict, new_state: dict, *, outbox_rows=(), keys=()) -> int:
    now = clock.now_iso()
    new_state = dict(new_state)
    c = _tx()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT rev, state_json, company_id, contact_id FROM flow_state WHERE flow_id=?",
                        (flow_id,)).fetchone()
        if row is None:
            raise FlowNotFound(flow_id)
        if int(row["rev"]) != int(expected_rev):
            raise StaleRevision(f"{flow_id}: expected rev {expected_rev}, found {row['rev']}")
        old = json.loads(row["state_json"])
        new_rev = int(expected_rev) + 1
        new_state["rev"] = new_rev
        d = event.get("data") or {}
        reason = d.get("reason") or d.get("intent") or d.get("kind") or d.get("action") or d.get("decision")
        c.execute("INSERT INTO thread_events(flow_id,seq,at,event_type,from_state,to_state,reason,actor,payload_json)"
                  " VALUES (?,?,?,?,?,?,?,?,?)",
                  (flow_id, new_rev, event.get("at") or now, event.get("type") or "unknown",
                   old["st"]["state"], new_state["st"]["state"], reason, event.get("actor") or "system", _j(event)))
        active = 0 if new_state["st"]["state"] in S.TERMINAL else 1
        c.execute("UPDATE flow_state SET rev=?, state_json=?, state_hash=?, active=?, updated_at=? WHERE flow_id=?",
                  (new_rev, _j(new_state), S.state_hash(new_state), active, now, flow_id))
        _write_thread(c, new_state, row["company_id"], row["contact_id"], now)
        for o in outbox_rows:
            c.execute("INSERT OR IGNORE INTO outbox(flow_id,step_key,kind,draft_id,status,rfc_message_id,not_before,"
                      "created_at,updated_at) VALUES (?,?,?,?,'queued',?,?,?,?)",
                      (flow_id, o["step_key"], o["kind"], o.get("draft_id"), o.get("rfc_message_id"),
                       o.get("not_before"), now, now))
        for key_type, value in keys:
            if value:
                c.execute("INSERT OR IGNORE INTO flow_keys(key_type,key_value,flow_id,created_at) VALUES (?,?,?,?)",
                          (key_type, str(value), flow_id, now))
        c.execute("COMMIT")
        return new_rev
    except BaseException:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


def step(flow_id: str, event: dict, *, outbox_rows=(), keys=()) -> tuple[dict, list[dict]]:
    """load -> apply -> commit; on a stale revision reload and retry (at most STEP_RETRIES times)."""
    last = None
    for _ in range(STEP_RETRIES):
        st = load(flow_id)
        if st is None:
            raise FlowNotFound(flow_id)
        new, effects = S.apply(st, event)
        try:
            rev = commit(flow_id, st["rev"], event, new, outbox_rows=outbox_rows, keys=keys)
        except StaleRevision as e:
            last = e
            continue
        new["rev"] = rev
        return new, effects
    raise last or StaleRevision(flow_id)


# --- rebuild from the event log ---------------------------------------------------------------------------
def events(flow_id: str) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT seq, event_type, payload_json FROM thread_events WHERE flow_id=? ORDER BY seq",
                         (flow_id,)).fetchall()
    return [{"seq": r["seq"], "type": r["event_type"], "payload": json.loads(r["payload_json"] or "{}")} for r in rows]


def rebuild(flow_id: str, *, save: bool = False) -> dict:
    evs = events(flow_id)
    if not evs or evs[0]["type"] != "created":
        raise FlowNotFound(flow_id)
    st = evs[0]["payload"]["state"]
    for e in evs[1:]:
        st, _ = S.apply(st, e["payload"])
        st["rev"] = e["seq"]
    if save:
        cur = load(flow_id)
        if cur is not None and S.state_hash(cur) != S.state_hash(st):
            with db.connect() as c:
                c.execute("UPDATE flow_state SET state_json=?, state_hash=?, rev=?, updated_at=? WHERE flow_id=?",
                          (_j(st), S.state_hash(st), st["rev"], clock.now_iso(), flow_id))
    return st


def drift(flow_id: str) -> bool:
    """True when the stored snapshot differs from a replay of the event log (nightly check, 2A rule 3)."""
    cur = load(flow_id)
    return cur is None or S.state_hash(cur) != S.state_hash(rebuild(flow_id))


# --- keys ---------------------------------------------------------------------------------------------------
def add_key(flow_id: str, key_type: str, value) -> None:
    if not value:
        return
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO flow_keys(key_type,key_value,flow_id,created_at) VALUES (?,?,?,?)",
                  (key_type, str(value), flow_id, clock.now_iso()))


def resolve_key(key_type: str, value) -> str | None:
    if not value:
        return None
    with db.connect() as c:
        r = c.execute("SELECT flow_id FROM flow_keys WHERE key_type=? AND key_value=?", (key_type, str(value))).fetchone()
    return r[0] if r else None


# --- leases ---------------------------------------------------------------------------------------------------
def lease(flow_id: str, owner: str, seconds: int = 120) -> bool:
    now = clock.now()
    until = clock.iso(now + timedelta(seconds=seconds))
    c = _tx()
    try:
        c.execute("BEGIN IMMEDIATE")
        cur = c.execute("UPDATE flow_state SET lease_owner=?, lease_until=? WHERE flow_id=? AND "
                        "(lease_owner IS NULL OR lease_until IS NULL OR lease_until<? OR lease_owner=?)",
                        (owner, until, flow_id, clock.iso(now), owner))
        c.execute("COMMIT")
        return cur.rowcount == 1
    except BaseException:
        c.execute("ROLLBACK")
        raise
    finally:
        c.close()


def release(flow_id: str, owner: str) -> None:
    with db.connect() as c:
        c.execute("UPDATE flow_state SET lease_owner=NULL, lease_until=NULL WHERE flow_id=? AND lease_owner=?",
                  (flow_id, owner))


# --- messages -------------------------------------------------------------------------------------------------
def add_message(flow_id: str, direction: str, **cols) -> int:
    """Insert a message row; a repeated provider_message_id returns the existing row id (dedupe)."""
    vals = {k: v for k, v in cols.items() if k in _MSG_COLS}
    if isinstance(vals.get("raw_headers_json"), dict):
        vals["raw_headers_json"] = _j(vals["raw_headers_json"])
    if isinstance(vals.get("references_hdr"), (list, tuple)):
        vals["references_hdr"] = " ".join(vals["references_hdr"])
    vals.setdefault("at", clock.now_iso())
    names = ["flow_id", "direction"] + list(vals) + ["created_at"]
    params = [flow_id, direction] + list(vals.values()) + [clock.now_iso()]
    with db.connect() as c:
        pmid = vals.get("provider_message_id")
        if pmid:
            r = c.execute("SELECT id FROM messages WHERE provider_message_id=?", (pmid,)).fetchone()
            if r:
                return r[0]
        cur = c.execute(f"INSERT INTO messages({','.join(names)}) VALUES ({','.join('?' * len(names))})", params)
        return cur.lastrowid


def messages_for(flow_id: str, limit: int = 50) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM (SELECT * FROM messages WHERE flow_id=? ORDER BY at DESC, id DESC LIMIT ?) "
                         "ORDER BY at, id", (flow_id, limit)).fetchall()
    return [dict(r) for r in rows]


# --- the person queue -------------------------------------------------------------------------------------------
def add_queue_item(kind: str, reason: str, flow_id=None, payload=None, urgent=False, due_at=None) -> int:
    """Add an item for a person. An identical open item (same flow, kind, reason) is reused, so a repeated
    failure never floods the queue."""
    with db.connect() as c:
        r = c.execute("SELECT id, urgent FROM queue_items WHERE resolved_at IS NULL AND kind=? AND reason IS ? "
                      "AND flow_id IS ?", (kind, reason, flow_id)).fetchone()
        if r:
            if urgent and not r["urgent"]:
                c.execute("UPDATE queue_items SET urgent=1 WHERE id=?", (r["id"],))
            return r["id"]
        cur = c.execute("INSERT INTO queue_items(flow_id,kind,reason,payload_json,urgent,due_at,created_at) "
                        "VALUES (?,?,?,?,?,?,?)", (flow_id, kind, reason, _j(payload or {}), 1 if urgent else 0,
                                                   due_at, clock.now_iso()))
        return cur.lastrowid


def resolve_queue_item(item_id: int, resolution: str) -> None:
    with db.connect() as c:
        c.execute("UPDATE queue_items SET resolved_at=?, resolution=? WHERE id=? AND resolved_at IS NULL",
                  (clock.now_iso(), resolution, item_id))


def open_queue_items(flow_id=None, kind=None) -> list[dict]:
    q, p = "SELECT * FROM queue_items WHERE resolved_at IS NULL", []
    if flow_id is not None:
        q += " AND flow_id=?"
        p.append(flow_id)
    if kind is not None:
        q += " AND kind=?"
        p.append(kind)
    with db.connect() as c:
        rows = c.execute(q + " ORDER BY urgent DESC, id", p).fetchall()
    return [dict(r) for r in rows]
