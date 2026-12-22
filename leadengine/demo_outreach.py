"""Demo, part 2: the outreach loop on the sandbox leads, end to end, with the fake sender.

  1. Manual mode: a 'human' edits and sends the drafts for the top 3 leads (fake sender).
     Every send is captured (edit ratio, one-line edit summary) and shadow-compared.
  2. Outcomes arrive: one reply, deliveries.
  3. The learner proposes style rules; the sandbox approves them (on the real dashboard you do).
  4. Readiness is computed ("not ready yet", with the reasons).
  5. Autopilot ON (with the explicit override, since the sandbox is far below the bar):
     one lead is held as the review sample, one is held for an invented fact, one sends itself.
  6. Autopilot OFF (kill switch). The held drafts wait in the review queue.
Nothing here can send a real email: demo mode always uses the fake sender."""
from __future__ import annotations

import re

from . import config, db
from .outreach import autopilot, learner, sending, senders, shadow, store


def human_edit(body: str) -> str:
    """What the sandbox 'human' does to every AI draft: drop the small-talk opener and the generic paragraph."""
    paras = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
    keep = [p for p in paras if not learner.OPENER.search(p.strip())
            and not re.search(r"\b(we work with|teams like yours)\b", p, re.I)]
    return "\n\n".join(keep)


def run(log=print) -> None:
    assert config.DEMO, "demo_outreach only runs in the sandbox"
    log("")
    log("Demo · outreach loop (fake sender: nothing leaves this machine)")
    runs = db.list_runs(1)
    rid = runs[0]["id"] if runs else None
    top = sorted([c for c in db.list_companies() if c["run_id"] == rid and c.get("rank")], key=lambda c: c["rank"])
    fake = senders.fake()

    log("  1. Manual mode: review, edit and send the top 3")
    for c in top[:3]:
        d = store.current_draft(c["id"])
        if not d:
            continue
        subject = d["subject"].replace(" and your audit", " · SOC 2") if c["rank"] == 3 else d["subject"]
        from .outreach import drafter
        v2 = drafter.save_human_edit(d["id"], subject, human_edit(d["body"]))
        log(f"   #{c['rank']} {c['name']}: edited (v{store.get_draft(v2)['version']}), sending")
        res = sending.send_draft(v2, mode="manual", actor="human (sandbox)", learn="now", log=log)
        if not res["ok"]:
            log(f"    blocked: {res['blocks']}")
            continue
        s = store.get_send(res["send_id"])
        log(f"    edit ratio {round(s['edit_ratio'] * 100)}% · “{s['edit_summary']}”")
        if c["rank"] == 2:
            # After two edits the learner has something to go on: approve what it proposed.
            for r in store.list_rules("proposed"):
                store.set_rule_status(r["id"], "approved")
                store.audit("human (sandbox)", "style rule approved", rule_id=r["id"], rule=r["rule"])
                log(f"    style rule approved: {r['rule']}")

    log("  2. Outcomes from the provider")
    sends = {s["company_id"]: s for s in store.list_sends(ok_only=True)}
    for c, outcome in zip(top[:3], ["replied", "delivered", "delivered"]):
        if c["id"] in sends:
            fake.outcomes[sends[c["id"]]["provider_message_id"]] = outcome
    sending.poll_outcomes(log=log)

    r = shadow.readiness()
    log(f"  3. Readiness {r['score']}/100 · {'READY' if r['ready'] else 'not ready yet: ' + '; '.join(r['reasons'])}")

    log("  4. Autopilot ON (override: the sandbox is below the bar on purpose)")
    autopilot.set_on(True, actor="human (sandbox)", override=True)
    res = autopilot.run(rid, log=log)
    log(f"    autopilot: {res['sent']} sent itself, {res['held']} held, {res['sampled']} sampled for review")
    for s in store.list_sends(mode="auto", ok_only=True):
        fake.outcomes[s["provider_message_id"]] = "delivered"
    sending.poll_outcomes(log=log)

    log("  5. Kill switch: autopilot OFF")
    off = autopilot.set_on(False, actor="human (sandbox)", reason="end of demo")
    log(f"    autopilot OFF · {off['returned_to_review']} queued draft(s) returned to review")
    r = shadow.readiness()
    log(f"  Readiness now {r['score']}/100 · {r['sent']} sent · median disagreement "
        f"{'—' if r['median_disagreement'] is None else str(round(r['median_disagreement'])) + '/100'} · "
        f"{r['shadow_runs']} shadow comparisons")
