"""Shadow mode and the readiness score.

After each manual send, the learner quietly redrafts the same lead (with examples and approved
rules, never seeing this lead's own sent email) and compares its draft with what the human sent.
Nothing from shadow mode is ever sent. Readiness summarises those comparisons."""
from __future__ import annotations

import statistics

from .. import db
from . import disagreement, drafter, guardrails, learner, settings, store


def compare(send_id: int, log=print) -> int | None:
    s = store.get_send(send_id)
    if not s or s["error"]:
        return None
    company = db.get_company(s["company_id"])
    contact = next((c for c in company.get("contacts") or [] if c["id"] == s["contact_id"]), None) or company.get("poc")
    g = drafter.generate(company, contact, learning=True, exclude_company=company["id"], log=log)
    shadow_text = learner.as_text(g["subject"], g["body"])
    draft = {"subject": g["subject"], "body": g["body"], "claims": g["claims"],
             "held_reason": "; ".join(g["check"]["problems"]) or None}
    gt = guardrails.gate(draft, company, contact, shadow=True)
    sim = learner.similarity(shadow_text, s["final_text"] or "")
    # The disagreement the human would have had with today's learner (structural + rule judge: no extra LLM call).
    dis = disagreement.score(shadow_text, s["final_text"] or "", use_llm=False)["score"]
    sid = store.add_shadow(send_id=send_id, company_id=company["id"], subject=g["subject"], body=g["body"],
                           similarity=sim, edit_ratio=round(1 - sim, 3), disagreement=dis,
                           passed_gate=int(gt["passed"]), gate=gt, examples=g["examples"], rules=g["rules"])
    store.audit("system", "shadow comparison", company_id=company["id"], send_id=send_id, similarity=sim,
                disagreement=dis, passed_gate=gt["passed"], examples=g["examples"], rules=g["rules"])
    log(f"    shadow draft: {round(sim * 100)}% the same as what was sent · disagreement {round(dis)}/100 · "
        f"gate {'passed' if gt['passed'] else 'failed'}")
    return sid


def readiness() -> dict:
    sends = store.list_sends(limit=1000, ok_only=True)
    manual = [s for s in sends if s["send_mode"] == "manual"]   # newest first
    w = settings.READY_WINDOW
    ratios = [s["edit_ratio"] for s in manual if s["edit_ratio"] is not None]
    median_now = statistics.median(ratios[:w]) if ratios else None
    median_before = statistics.median(ratios[w:2 * w]) if len(ratios) > w else None
    if median_now is None or median_before is None:
        trend = "not enough data"
    elif median_now < median_before - 0.02:
        trend = "improving"
    elif median_now > median_before + 0.02:
        trend = "getting worse"
    else:
        trend = "flat"
    real = [s for s in sends if s["provider"] not in ("dryrun", "fake", "sim")]   # sim = learn-sim history, never sent
    pool = real or sends
    replied = sum(s["outcome"] == "replied" for s in pool)
    window = sends[:settings.OUTCOME_WINDOW]
    bounces = sum(s["outcome"] == "bounced" for s in window)
    complaints = sum(s["outcome"] == "complained" for s in window)
    mem = [m for m in store.list_memory(limit=1000, usable_only=True) if m["send_mode"] == "manual"]  # newest first
    dis = [m["score"] for m in mem if m["score"] is not None]
    dis_now = statistics.median(dis[:w]) if dis else None
    dis_trend = disagreement.trend(list(reversed([{"score": x} for x in dis])))
    shadows = store.list_shadows(limit=w)
    shadow_dis = [x["disagreement"] for x in shadows if x.get("disagreement") is not None]
    gate_rate = (sum(x["passed_gate"] for x in shadows) / len(shadows)) if shadows else None
    sim = statistics.median([x["similarity"] for x in shadows]) if shadows else None

    reasons = []
    if len(sends) < settings.READY_MIN_SENT:
        reasons.append(f"{len(sends)} of {settings.READY_MIN_SENT} emails sent so far")
    if dis_now is not None:   # the disagreement score is the main measure; edit ratio only for old data
        if dis_now > settings.READY_MAX_DISAGREEMENT:
            reasons.append(f"median disagreement is {round(dis_now)}/100 (bar: {round(settings.READY_MAX_DISAGREEMENT)} or less)")
    elif median_now is None:
        reasons.append("no human edits measured yet")
    elif median_now > settings.READY_MAX_MEDIAN_EDIT:
        reasons.append(f"median edit is {round(median_now * 100)}% (bar: {round(settings.READY_MAX_MEDIAN_EDIT * 100)}% or less)")
    if gate_rate is None:
        reasons.append("no shadow drafts yet")
    elif gate_rate < settings.READY_MIN_GATE_PASS:
        reasons.append(f"{round(gate_rate * 100)}% of shadow drafts pass the gate (bar: {round(settings.READY_MIN_GATE_PASS * 100)}%)")
    if bounces or complaints:
        reasons.append(f"{bounces} bounce(s), {complaints} complaint(s) in the last {len(window)} emails")
    # 0-100 score: an average of how close each measure is to its bar.
    parts = [min(1, len(sends) / max(settings.READY_MIN_SENT, 1))]
    if dis_now is not None:
        parts.append(min(1, settings.READY_MAX_DISAGREEMENT / max(dis_now, 1e-6)))
    else:
        parts.append(0 if median_now is None else min(1, settings.READY_MAX_MEDIAN_EDIT / max(median_now, 1e-6)))
    parts.append(0 if gate_rate is None else min(1, gate_rate / settings.READY_MIN_GATE_PASS))
    parts.append(0 if (bounces or complaints) else 1)
    return {
        "ready": not reasons, "score": round(100 * sum(parts) / len(parts)), "reasons": reasons,
        "sent": len(sends), "sent_manual": len(manual), "sent_auto": len(sends) - len(manual),
        "median_edit": median_now, "median_edit_before": median_before, "trend": trend,
        "median_disagreement": dis_now, "disagreement_trend": dis_trend,
        "shadow_disagreement": round(statistics.median(shadow_dis), 1) if shadow_dis else None,
        "reply_rate": round(replied / len(pool), 3) if pool else None, "replies": replied,
        "reply_rate_basis": "real sends" if real else "dry-run / sandbox sends",
        "bounces": bounces, "complaints": complaints, "shadow_runs": len(shadows),
        "shadow_gate_rate": None if gate_rate is None else round(gate_rate, 3),
        "shadow_similarity": sim,
        "bar": {"min_sent": settings.READY_MIN_SENT, "max_median_edit": settings.READY_MAX_MEDIAN_EDIT,
                "max_disagreement": settings.READY_MAX_DISAGREEMENT,
                "min_gate_pass": settings.READY_MIN_GATE_PASS, "window": w},
    }
