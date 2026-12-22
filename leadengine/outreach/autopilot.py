"""The autopilot toggle and the automatic send loop.

OFF (default): the human reviews, edits and clicks Send.
ON: drafts that pass the confidence gate send themselves; 1 in AUTO_REVIEW_EVERY is still held
for review; anything uncertain stays in the review queue.
Kill switch: turning it OFF takes effect at once. Queued drafts go back to review and the loop
re-reads the toggle immediately before every single send."""
from __future__ import annotations

from .. import db
from . import drafter, guardrails, sending, settings, shadow, store


def state() -> dict:
    return store.get_setting("autopilot", {"on": False})


def is_on() -> bool:
    return bool(state().get("on"))


def set_on(on: bool, actor: str = "human", override: bool = False, reason: str = "") -> dict:
    if on:
        r = shadow.readiness()
        if not r["ready"] and not override:
            return {"ok": False, "needs_override": True, "readiness": r}
        store.set_setting("autopilot", {"on": True, "since": db.now(), "override": bool(not r["ready"]),
                                        "readiness_at_switch": r["score"]})
        store.set_setting("notice", None)
        store.audit(actor, "autopilot ON", readiness=r["score"], ready=r["ready"], override=override,
                    reasons=r["reasons"])
        return {"ok": True, "on": True, "readiness": r}
    store.set_setting("autopilot", {"on": False, "since": db.now(), "reason": reason or "turned off"})
    returned = 0
    for d in store.drafts_with_status("approved"):   # queued for auto-send: back to the human
        store.set_draft_status(d["id"], "draft", "Autopilot was turned off before this was sent")
        returned += 1
    store.audit(actor, "autopilot OFF", reason=reason or "turned off", returned_to_review=returned)
    return {"ok": True, "on": False, "returned_to_review": returned}


def _sampled() -> bool:
    """The 1st, (N+1)th, (2N+1)th... gate-passing auto draft is held for a human look."""
    n = store.get_setting("auto_counter", 0)
    store.set_setting("auto_counter", n + 1)
    return settings.AUTO_REVIEW_EVERY > 0 and n % settings.AUTO_REVIEW_EVERY == 0


def run(run_id: int | None = None, log=print, on_sent=None) -> dict:
    """Draft (with the learner) and gate today's top leads; send the ones that pass."""
    out = {"sent": 0, "held": 0, "sampled": 0, "stopped": False}
    if not is_on():
        return out
    if run_id is None:
        last = db.list_runs(1)
        run_id = last[0]["id"] if last else None
    queue = []
    for c in db.list_companies():
        if c.get("run_id") != run_id or not c.get("rank"):
            continue
        cur = store.current_draft(c["id"])
        if cur and cur["status"] in ("sent", "discarded", "edited"):
            continue   # sent already, or a human is working on it
        if not cur or cur["status"] == "failed" or (cur["created_by"] == "ai" and cur["status"] == "draft"):
            # Untouched AI drafts are redrafted so they use the latest examples and approved rules.
            did = drafter.create_draft(c["id"], actor="autopilot", log=log)
            cur = store.get_draft(did) if did else None
        if not cur:
            continue
        company, contact = db.get_company(c["id"]), None
        contact = next((x for x in company.get("contacts") or [] if x["id"] == cur.get("contact_id")), None) or company.get("poc")
        g = guardrails.gate(cur, company, contact)
        if not g["passed"]:
            store.set_draft_status(cur["id"], "draft", "Autopilot did not send it: " + "; ".join(g["reasons"])[:500])
            store.audit("autopilot", "held for review", company_id=c["id"], draft_id=cur["id"], reasons=g["reasons"])
            log(f"    autopilot held {c['name']}: {g['reasons'][0] if g['reasons'] else ''}")
            out["held"] += 1
            continue
        if _sampled():
            store.set_draft_status(cur["id"], "draft", f"Sampled for human review (1 in {settings.AUTO_REVIEW_EVERY} auto emails)")
            store.audit("autopilot", "sampled for review", company_id=c["id"], draft_id=cur["id"], gate=g)
            log(f"    autopilot passed {c['name']} but held it as the review sample")
            out["sampled"] += 1
            continue
        store.set_draft_status(cur["id"], "approved", None)
        queue.append((c, cur, g))
    for c, d, g in queue:
        if not is_on():   # kill switch: re-read before every send
            out["stopped"] = True
            log("    autopilot was turned off: stopping")
            break
        if store.get_draft(d["id"])["status"] != "approved":
            continue
        res = sending.send_draft(d["id"], mode="auto", actor="autopilot", learn="now" if _sync() else "background",
                                 log=log, audit_extra={"gate": g})
        if res["ok"]:
            out["sent"] += 1
            if on_sent:
                on_sent(c, res)
        else:
            store.set_draft_status(d["id"], "draft", "Autopilot could not send: " + "; ".join(res["blocks"])[:500])
            out["held"] += 1
    return out


def _sync() -> bool:
    from .. import config
    return config.DEMO
