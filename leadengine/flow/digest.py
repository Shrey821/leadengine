"""Daily digest (10.7): what the agent sent, held and escalated in one day. `build()` returns a dict that an
endpoint can return as-is; `text()` renders it for the console or an email to Shreyansh. Reads only."""
from __future__ import annotations

from datetime import timedelta

from .. import db
from . import clock


def _rows(sql: str, args=()) -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute(sql, args)]


def build(day: str | None = None) -> dict:
    """day = 'YYYY-MM-DD' (UTC); default today on the engine clock."""
    day = day or clock.now_iso()[:10]
    a = f"{day}T00:00:00Z"
    b = clock.iso(clock.parse(a) + timedelta(days=1))
    names = """LEFT JOIN flow_state f ON f.flow_id = x.flow_id LEFT JOIN companies co ON co.id = f.company_id"""
    sent = _rows(f"SELECT x.flow_id, co.name AS company, x.kind, x.subject, x.at FROM messages x {names} "
                 "WHERE x.direction='out' AND x.at>=? AND x.at<? ORDER BY x.at", (a, b))
    held = _rows(f"SELECT x.id AS draft_id, x.flow_id, co.name AS company, x.kind, x.status, x.hold_reason, "
                 f"x.created_at FROM flow_drafts x {names} WHERE x.status IN ('held','review') AND x.created_at>=? "
                 "AND x.created_at<? ORDER BY x.created_at", (a, b))
    escalated = _rows(f"SELECT x.id AS queue_id, x.flow_id, co.name AS company, x.kind, x.reason, x.urgent, "
                      f"x.created_at FROM queue_items x {names} WHERE x.kind IN ('handoff','urgent','step_failed',"
                      "'watchdog','unmatched','service') AND x.created_at>=? AND x.created_at<? ORDER BY x.urgent DESC, "
                      "x.created_at", (a, b))
    replies = _rows("SELECT classified_intent AS intent, COUNT(*) AS n FROM messages WHERE direction='in' AND at>=? "
                    "AND at<? GROUP BY classified_intent", (a, b))
    booked = _rows(f"SELECT x.flow_id, co.name AS company, x.start_utc FROM bookings x {names} "
                   "WHERE x.created_at>=? AND x.created_at<? AND x.status IN ('booked','moved')", (a, b))
    return {"date": day, "counts": {"sent": len(sent), "held": len(held), "escalated": len(escalated),
                                    "replies": sum(r["n"] for r in replies), "booked": len(booked)},
            "sent": sent, "held": held, "escalated": escalated, "booked": booked,
            "replies_by_intent": {r["intent"] or "unread": r["n"] for r in replies}}


def text(d: dict | None = None) -> str:
    d = d or build()
    c = d["counts"]
    out = [f"Daily digest {d['date']}: {c['sent']} sent, {c['held']} waiting for you, {c['escalated']} escalated, "
           f"{c['replies']} replies, {c['booked']} calls booked"]
    if d["sent"]:
        out.append("\nSent:")
        out += [f"  {r['at'][11:16]}  {r['company'] or r['flow_id']}: {r['kind']} ({r['subject'] or ''})" for r in d["sent"]]
    if d["held"]:
        out.append("\nWaiting for you (review or held):")
        out += [f"  #{r['draft_id']} {r['company'] or r['flow_id']}: {r['kind']} [{r['status']}]"
                + (f" {r['hold_reason'][:90]}" if r.get("hold_reason") else "") for r in d["held"]]
    if d["escalated"]:
        out.append("\nEscalated:")
        out += [f"  {'URGENT ' if r['urgent'] else ''}{r['company'] or r['flow_id'] or '-'}: {r['kind']}: "
                f"{(r['reason'] or '')[:100]}" for r in d["escalated"]]
    if d["booked"]:
        out.append("\nBooked:")
        out += [f"  {r['company'] or r['flow_id']}: {r['start_utc']}" for r in d["booked"]]
    return "\n".join(out)
