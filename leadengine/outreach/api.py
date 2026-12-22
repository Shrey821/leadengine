"""Dashboard API for phase 2/3: drafts, review and send, progress, learning, autopilot, exports."""
from __future__ import annotations

import csv
import io
import threading
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from .. import config, db
from . import (autopilot, disagreement, drafter, grounding, guardrails, learner, retrieval, sending, settings,
               shadow, store)
from .senders import get_sender, provider_name

router = APIRouter()


class DraftIn(BaseModel):
    subject: str
    body: str


class SendIn(BaseModel):
    override_pattern: bool = False
    override_facts: bool = False


class ToggleIn(BaseModel):
    on: bool
    override: bool = False


class OutcomeIn(BaseModel):
    outcome: str


class RuleIn(BaseModel):
    status: str


class SuppressIn(BaseModel):
    value: str
    reason: str = "added by hand"


def _company(company_id: int) -> dict:
    c = db.get_company(company_id)
    if not c:
        raise HTTPException(404, "company not found")
    return c


# --- outreach for one company --------------------------------------------------------------
@router.get("/api/companies/{company_id}/outreach")
def outreach(company_id: int):
    c = _company(company_id)
    contact = c.get("poc")
    cur = store.current_draft(company_id)
    index = grounding.build_index(c, contact)
    out = {"draft": cur, "versions": [{k: v[k] for k in ("id", "version", "created_by", "source", "status", "created_at")}
                                      for v in store.drafts_for(company_id)],
           "contact": contact, "to_status": guardrails.email_status(contact),
           "name_check": guardrails.name_match(c, contact) if contact else [],
           "evidence": list(index.values()), "provider": provider_name(), "real_provider": get_sender().real,
           "sends": [s for s in store.list_sends(limit=50) if s["company_id"] == company_id],
           "autopilot": autopilot.is_on()}
    if cur:
        out["preview"] = sending.preview(cur["id"])
        # How far the human has moved from the AI draft so far (structural only: no LLM call per keystroke).
        base = store.base_ai_draft(company_id, cur["version"]) or cur
        if cur["created_by"] == "human":
            live = disagreement.score(learner.as_text(base["subject"], base["body"]),
                                      learner.as_text(cur["subject"], cur["body"]), use_llm=False)
            out["disagreement"] = {k: live[k] for k in ("score", "severity", "categories", "reasons", "words_added",
                                                         "words_removed", "lines_added", "lines_removed")}
        names = {x["id"]: x["name"] for x in db.list_companies()}
        out["retrieval"] = [{**r, "company": names.get(r["company_id"], "?")}
                            for r in (cur.get("gate") or {}).get("retrieval") or []]
    out["profile"] = retrieval.describe(retrieval.profile(c, contact))
    return out


@router.post("/api/companies/{company_id}/draft")
def regenerate(company_id: int):
    c = _company(company_id)
    if not (c.get("poc") or {}).get("email"):
        raise HTTPException(400, "No point-of-contact email for this company yet")
    cur = store.current_draft(company_id)
    if cur and cur["status"] in ("draft", "edited", "approved"):
        store.set_draft_status(cur["id"], "discarded")
    did = drafter.create_draft(company_id, actor="human", log=lambda *_: None)
    return store.get_draft(did)


@router.put("/api/drafts/{draft_id}")
def save(draft_id: int, body: DraftIn):
    d = store.get_draft(draft_id)
    if not d:
        raise HTTPException(404)
    if d["status"] in ("sent", "discarded"):
        raise HTTPException(400, f"This draft is already {d['status']}")
    if not body.subject.strip() or not body.body.strip():
        raise HTTPException(400, "Subject and body cannot be empty")
    return store.get_draft(drafter.save_human_edit(draft_id, body.subject, body.body))


@router.post("/api/drafts/{draft_id}/preview")
def send_preview(draft_id: int, body: SendIn):
    return sending.preview(draft_id, "manual", body.override_pattern, body.override_facts)


@router.post("/api/drafts/{draft_id}/send")
def send(draft_id: int, body: SendIn):
    res = sending.send_draft(draft_id, "manual", body.override_pattern, body.override_facts, actor="human",
                             learn="now" if config.DEMO else "background", log=lambda *_: None)
    if not res["ok"]:
        raise HTTPException(400, " · ".join(res["blocks"]))
    return res


@router.post("/api/drafts/{draft_id}/discard")
def discard(draft_id: int):
    d = store.get_draft(draft_id)
    if not d:
        raise HTTPException(404)
    store.set_draft_status(draft_id, "discarded")
    store.audit("human", "draft discarded", company_id=d["company_id"], draft_id=draft_id)
    return {"ok": True}


# --- progress -------------------------------------------------------------------------------
STAGES = ["drafted", "edited", "sent", "delivered", "replied"]


def _progress_rows() -> list[dict]:
    sends_by = {}
    for s in reversed(store.list_sends(limit=2000)):
        sends_by.setdefault(s["company_id"], []).append(s)
    rows = []
    for c in db.list_companies():
        cur = store.current_draft(c["id"])
        sends = sends_by.get(c["id"], [])
        if not cur and not sends:
            continue
        ok = [s for s in sends if not s["error"]]
        last = ok[-1] if ok else None
        if last:
            stage = last["outcome"]
        elif cur and cur["status"] == "failed":
            stage = "failed"
        elif cur and cur["status"] == "discarded":
            stage = "discarded"
        elif cur and cur["created_by"] == "human":
            stage = "edited"
        else:
            stage = "drafted"
        rows.append({
            "company_id": c["id"], "company": c["name"], "rank": c.get("rank"), "score": c.get("score"),
            "tier": c.get("tier"), "poc": c.get("poc"), "to_status": guardrails.email_status(c.get("poc")),
            "stage": stage, "draft_status": cur and cur["status"], "held_reason": cur and cur["held_reason"],
            "note": cur and cur.get("note"),
            "versions": cur and cur["version"], "sends": sends, "last_send": last,
            "updated": (last or {}).get("outcome_at") or (last or {}).get("sent_at") or (cur or {}).get("created_at"),
        })
    rows.sort(key=lambda r: r["updated"] or "", reverse=True)
    return rows


@router.get("/api/progress")
def progress():
    rows = _progress_rows()
    counts = {}
    for r in rows:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    return {"rows": rows, "counts": counts, "sent_today": store.sends_today(), "daily_cap": settings.DAILY_SEND_CAP}


@router.post("/api/sends/{send_id}/outcome")
def set_outcome(send_id: int, body: OutcomeIn):
    if body.outcome == "unsubscribed":
        s = store.get_send(send_id)
        if not s:
            raise HTTPException(404)
        store.suppress(s["to_email"], "asked to unsubscribe")
        store.audit("human", "unsubscribed", company_id=s["company_id"], send_id=send_id)
        return {"ok": True}
    if not sending.record_outcome(send_id, body.outcome, "human"):
        raise HTTPException(400, "Unknown send, or that outcome would step backwards")
    return {"ok": True}


@router.post("/api/outcomes/check")
def check_outcomes():
    return {"new": sending.poll_outcomes(log=lambda *_: None)}


@router.post("/webhooks/resend")
async def resend_webhook(request: Request):
    from .senders import resend
    raw = await request.body()
    try:
        o = resend.parse_webhook(raw, dict(request.headers))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if o:
        sending.record_by_message_id(o.message_id, o.outcome, "resend webhook", o.at)
    return {"ok": True}


# --- learning, readiness, autopilot ------------------------------------------------------------
@router.get("/api/learning")
def learning():
    sends = store.list_sends(limit=200, ok_only=True)
    return {"readiness": shadow.readiness(), "rules": store.list_rules(), "shadows": store.list_shadows(50),
            "edits": [{k: s[k] for k in ("id", "company_id", "edit_ratio", "edit_summary", "send_mode", "sent_at", "outcome")}
                      for s in sends],
            "disagreements": [{**{k: m[k] for k in (
                "send_id", "company_id", "send_mode", "score", "severity", "structural", "llm_score", "judge",
                "categories", "reasons", "words_added", "words_removed", "lines_added", "lines_removed",
                "subject_changed", "retrieved", "created_at", "outcome")}, "segment": retrieval.describe(m["profile"])}
                for m in store.list_memory(limit=200)],
            "retrieval_mode": settings.RETRIEVAL_MODE, "embeddings": bool(settings.EMBED_MODEL),
            "companies": {c["id"]: c["name"] for c in db.list_companies()}}


@router.post("/api/style-rules/{rule_id}")
def decide_rule(rule_id: int, body: RuleIn):
    if body.status not in ("approved", "rejected", "proposed"):
        raise HTTPException(400, "status must be approved, rejected or proposed")
    store.set_rule_status(rule_id, body.status)
    store.audit("human", f"style rule {body.status}", rule_id=rule_id)
    return {"ok": True}


@router.get("/api/autopilot")
def autopilot_state():
    return {**autopilot.state(), "readiness": shadow.readiness(), "notice": store.get_setting("notice")}


@router.post("/api/autopilot")
def toggle(body: ToggleIn):
    res = autopilot.set_on(body.on, actor="human", override=body.override)
    if res.get("ok") and body.on and not config.DEMO:
        threading.Thread(target=autopilot.run, kwargs={"log": lambda *_: None}, daemon=True).start()
    elif res.get("ok") and body.on:
        autopilot.run(log=lambda *_: None)
    return res


@router.get("/api/audit")
def audit():
    return store.list_audit(300)


@router.get("/api/suppression")
def suppression():
    return store.list_suppression()


@router.post("/api/suppression")
def add_suppression(body: SuppressIn):
    if not body.value.strip():
        raise HTTPException(400, "Give an email address or a domain")
    store.suppress(body.value, body.reason)
    store.audit("human", "suppressed", value=body.value.strip().lower(), reason=body.reason)
    return {"ok": True}


@router.delete("/api/suppression/{value}")
def remove_suppression(value: str):
    store.unsuppress(value)
    store.audit("human", "unsuppressed", value=value)
    return {"ok": True}


@router.get("/api/outreach/status")
def outreach_status():
    s = get_sender()
    ready, why = s.ready()
    return {"provider": provider_name(), "real": s.real, "ready": ready, "why": why,
            "sent_today": store.sends_today(), "daily_cap": settings.DAILY_SEND_CAP,
            "autopilot": autopilot.is_on(), "notice": store.get_setting("notice"),
            "sender_name": settings.SENDER_NAME, "placeholders": guardrails._placeholder_identity(),
            "auto_review_every": settings.AUTO_REVIEW_EVERY, "demo_redirect": settings.DEMO_REDIRECT_TO or None,
            "real_recipients": settings.ALLOW_REAL_RECIPIENTS}


# --- sources (citing) and CSV export -------------------------------------------------------------
SOURCE_NAMES = {"indeed.com": "Indeed", "linkedin.com": "LinkedIn", "wellfound.com": "Wellfound", "g2.com": "G2",
                "greenhouse.io": "Greenhouse", "lever.co": "Lever", "ashbyhq.com": "Ashby", "workable.com": "Workable",
                "techcrunch.com": "TechCrunch", "news.google.com": "Google News", "glassdoor.com": "Glassdoor",
                "crunchbase.com": "Crunchbase"}


def source_name(url: str, company_domain: str | None) -> str:
    host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    if not host:
        return ""
    if company_domain and (host == company_domain or host.endswith("." + company_domain)):
        return "Website"
    for d, n in SOURCE_NAMES.items():
        if host == d or host.endswith("." + d):
            return n
    return host


def sources_for(c: dict) -> list[dict]:
    """Where the evidence behind a company's score came from: [{name, count, signals}]."""
    out: dict[str, dict] = {}

    def add(url, signal):
        n = source_name(url, c.get("domain"))
        if n:
            e = out.setdefault(n, {"name": n, "count": 0, "signals": set(), "url": url})
            e["count"] += 1
            e["signals"].add(signal)
    if c.get("source_url"):
        add(c["source_url"], "funding news")
    for dim, v in (c.get("evidence") or {}).items():
        if dim.startswith("_") or not isinstance(v, dict):
            continue
        for q in v.get("evidence") or []:
            add(q.get("url"), grounding.LABELS.get(dim, dim))
    return [{**e, "signals": sorted(e["signals"])} for e in sorted(out.values(), key=lambda e: -e["count"])]


@router.get("/api/sources")
def all_sources():
    return {c["id"]: sources_for(c) for c in db.list_companies()}


def _csv(rows: list[dict], cols: list[str], name: str) -> Response:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/export/companies.csv")
def export_companies():
    rows = []
    for c in db.list_companies():
        p = c.get("poc") or {}
        rows.append({**{k: c.get(k) for k in ("name", "domain", "funding_stage", "funding_amount", "status", "score",
                                              "tier", "icp_fit", "rank", "disqualifier", "status_reason", "summary")},
                     "reasons": " | ".join(c.get("reasons") or []), "poc_name": p.get("name"), "poc_title": p.get("title"),
                     "poc_email": p.get("email"), "email_status": guardrails.email_status(p) if p else "",
                     "sources": ", ".join(f"{s['name']} ({s['count']})" for s in sources_for(c)),
                     "news_url": c.get("source_url")})
    return _csv(rows, list(rows[0].keys()) if rows else ["name"], "companies.csv")


@router.get("/api/export/progress.csv")
def export_progress():
    rows = []
    for r in _progress_rows():
        last = r["last_send"] or {}
        rows.append({"company": r["company"], "rank": r["rank"], "score": r["score"], "stage": r["stage"],
                     "poc": (r["poc"] or {}).get("name"), "email": (r["poc"] or {}).get("email"),
                     "email_status": r["to_status"], "sent_at": last.get("sent_at"), "mode": last.get("send_mode"),
                     "provider": last.get("provider"), "outcome": last.get("outcome"), "edit_ratio": last.get("edit_ratio"),
                     "edit_summary": last.get("edit_summary"), "held_reason": r["held_reason"] or r["note"]})
    return _csv(rows, list(rows[0].keys()) if rows else ["company"], "progress.csv")
