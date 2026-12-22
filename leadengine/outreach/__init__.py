"""Phase 2 (draft, review, send) and phase 3 (learn, shadow mode, autopilot).

Modules:
  settings    new environment variables (sender identity, provider, caps, readiness bar)
  store       new SQLite tables (drafts, sends, suppression, settings, style rules, shadow runs, audit log)
  grounding   evidence ids + the claim check
  drafter     LLM / template email drafts
  guardrails  every check before a send, and the autopilot confidence gate
  senders/    dryrun (default), fake (demo), gmail, resend
  sending     send a draft, record outcomes, bounce/complaint spike
  learner     edit capture, few-shot retrieval, style rules
  shadow      shadow comparisons and the readiness score
  autopilot   the toggle, kill switch and automatic send loop
"""
from __future__ import annotations


def pipeline_step(run_id: int, log=print) -> dict:
    """Step 6 of the daily run: draft emails for today's top leads (never sends), check for
    replies/bounces, then let autopilot send if it is ON."""
    from . import autopilot, drafter, sending
    out = {"drafted": 0, "auto_sent": 0}
    out["drafted"] = len(drafter.draft_for_top(run_id, log=log))
    try:
        sending.poll_outcomes(log=log)
    except Exception as e:
        log(f"  outcome check failed: {e}")
    if autopilot.is_on():
        log("  Autopilot is ON")
        res = autopilot.run(run_id, log=log)
        out["auto_sent"] = res["sent"]
        log(f"  autopilot: {res['sent']} sent, {res['held']} held, {res['sampled']} sampled for review")
    else:
        log("  Autopilot is OFF: drafts wait for review on the dashboard")
    return out
