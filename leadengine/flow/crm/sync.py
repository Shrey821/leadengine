"""CRM sync (section 8): on every state change, push the flow's payload to the CRM.

- Idempotent: the payload hash is compared with crm_links.last_payload_hash; same hash = no call at all.
  The provider's ids live in crm_links.crm_record_id (JSON), so a retry updates instead of creating.
- Never blocks email and never raises: failures are logged on crm_links (attempts, last_error) and
  retried with exponential backoff via retry_due(). A breaker-open ServiceUnavailable (flow.resilience)
  is skipped quietly: no attempt counted, next try when the service is expected back.
- After CRM_MAX_ATTEMPTS failures the link stops retrying (next_retry_at NULL) and the error stays visible
  in the dashboard health strip until the next state change triggers a fresh sync."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import timedelta

from ... import db
from . import get_provider, now_dt, now_iso
from .base import STAGES, STATE_TO_STAGE, NotConfigured, scrub

log = logging.getLogger("leadengine.crm")

DASHBOARD_URL = os.getenv("DASHBOARD_URL", "http://127.0.0.1:8000").rstrip("/")
CRM_BACKOFF_BASE_S = int(os.getenv("CRM_BACKOFF_BASE_S", "60") or 60)
CRM_BACKOFF_MAX_S = int(os.getenv("CRM_BACKOFF_MAX_S", "21600") or 21600)   # 6 hours
CRM_MAX_ATTEMPTS = int(os.getenv("CRM_MAX_ATTEMPTS", "8") or 8)


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _service_unavailable():
    try:
        from .. import resilience
        return resilience.ServiceUnavailable
    except (ImportError, AttributeError):
        return None


def stage_for(state: dict) -> str:
    crm_stage = (state.get("crm") or {}).get("stage")
    if crm_stage in STAGES:
        return crm_stage
    st = (state.get("st") or {}).get("state") or "drafted"
    stage = STATE_TO_STAGE.get(st)
    if st == "paused" or stage is None:
        stage = crm_stage if crm_stage in STAGES else "Emailed"
    rows = (state.get("msgs") or {}).get("rows") or []
    if stage == "Emailed" and any(len(r) > 1 and r[1] == "in" for r in rows):
        stage = "Replied"
    return stage


def evidence_summary(company: dict, limit: int = 4) -> list[str]:
    out = []
    if company.get("summary"):
        out.append(str(company["summary"])[:200])
    for key, ev in (company.get("evidence") or {}).items():
        if not isinstance(ev, dict):
            continue
        items = ev.get("evidence") or []
        if items and ev.get("value") not in (False, None, "none", "unknown"):
            out.append(f"{key}: {str(items[0].get('text', ''))[:160]}")
        if len(out) >= limit:
            break
    return out


def build_payload(flow_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM flow_state WHERE flow_id=?", (flow_id,)).fetchone()
        if not r:
            return None
        row = dict(r)
        contact = None
        if row.get("contact_id"):
            ct = c.execute("SELECT name, title, email FROM contacts WHERE id=?", (row["contact_id"],)).fetchone()
            contact = dict(ct) if ct else None
        last = c.execute("SELECT id, direction, at, subject, body_clean, body FROM messages WHERE flow_id=? "
                         "ORDER BY at DESC, id DESC LIMIT 1", (flow_id,)).fetchone()
    state = json.loads(row["state_json"] or "{}")
    company = db.get_company(row["company_id"]) or {"id": row["company_id"], "name": f"company {row['company_id']}"}
    who, st, book = state.get("who") or {}, state.get("st") or {}, state.get("book") or {}
    msg_rows = (state.get("msgs") or {}).get("rows") or []
    if msg_rows:
        m = msg_rows[-1]
        last_message = {"i": m[0], "dir": m[1], "at": m[2], "summary": m[5] if len(m) > 5 else ""}
    elif last:
        text = (last["body_clean"] or last["body"] or last["subject"] or "").strip().replace("\n", " ")
        last_message = {"i": last["id"], "dir": last["direction"], "at": last["at"], "summary": text[:160]}
    else:
        last_message = None
    poc = contact or company.get("poc") or {}
    return {
        "flow_id": flow_id,
        "company": {"id": row["company_id"], "name": company.get("name"), "domain": company.get("domain"),
                    "website": company.get("website")},
        "score": company.get("score"), "tier": company.get("tier") or who.get("tier"),
        "evidence_summary": evidence_summary(company),
        "poc": {"name": poc.get("name") or who.get("name"), "title": poc.get("title"), "email": poc.get("email")},
        "thread_link": f"{DASHBOARD_URL}/#flow/{flow_id}",
        "last_message": last_message,
        "call_time": book.get("start"),
        "owner": st.get("owner") or "agent",
        "state": st.get("state"),
        "stage": stage_for(state),
    }


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _link(company_id: int, system: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM crm_links WHERE company_id=? AND crm_system=?", (company_id, system)).fetchone()
    return dict(r) if r else None


def _save_link(company_id: int, system: str, **f) -> None:
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO crm_links(company_id, crm_system) VALUES (?,?)", (company_id, system))
        sets = ", ".join(f"{k}=?" for k in f)
        c.execute(f"UPDATE crm_links SET {sets} WHERE company_id=? AND crm_system=?", (*f.values(), company_id, system))


def sync_flow(flow_id: str, provider=None) -> bool:
    """True when the CRM matches the flow (synced now, or already up to date). Never raises."""
    try:
        payload = build_payload(flow_id)
        if payload is None:
            return False
        provider = provider or get_provider()
        if provider.name != "local":   # the local table (dashboard view + CSV export) always mirrors the CRM
            from .local import LocalCRM
            sync_flow(flow_id, LocalCRM())
        system, cid = provider.name, payload["company"]["id"]
        h = payload_hash(payload)
        link = _link(cid, system)
        if link and link.get("last_payload_hash") == h:
            return True
        ids = json.loads(link["crm_record_id"]) if link and link.get("crm_record_id") else {}
    except Exception as e:   # bad data must not break the caller either
        log.warning("crm sync for %s could not start: %s", flow_id, type(e).__name__)
        return False
    unavailable = _service_unavailable()
    try:
        ids = provider.sync(payload, ids)
    except Exception as e:
        if unavailable is not None and isinstance(e, unavailable):
            retry_at = getattr(e, "retry_at", None)
            _save_link(cid, system, last_error=f"paused: {getattr(e, 'status', '') or 'service unavailable'}",
                       next_retry_at=retry_at if isinstance(retry_at, str) else
                       (_iso(retry_at) if retry_at else _iso(now_dt() + timedelta(seconds=CRM_BACKOFF_BASE_S))))
            log.info("crm sync for %s skipped: crm service paused", flow_id)
            return False
        attempts = int((link or {}).get("attempts") or 0) + 1
        if isinstance(e, NotConfigured) or attempts >= CRM_MAX_ATTEMPTS:
            next_at = None   # a person has to fix it; no retry loop
        else:
            delay = min(CRM_BACKOFF_BASE_S * (2 ** (attempts - 1)), CRM_BACKOFF_MAX_S)
            next_at = _iso(now_dt() + timedelta(seconds=delay))
        err = scrub(f"{type(e).__name__}: {e}")
        _save_link(cid, system, attempts=attempts, last_error=err, next_retry_at=next_at)
        log.warning("crm sync for %s failed (attempt %d): %s", flow_id, attempts, err)
        return False
    _save_link(cid, system, crm_record_id=json.dumps(ids, sort_keys=True), last_payload_hash=h,
               last_synced_at=now_iso(), last_error=None, attempts=0, next_retry_at=None)
    return True


def retry_due(now: str | None = None, provider=None) -> int:
    """Retry links whose backoff has expired. Returns how many synced. Never raises."""
    now = now or now_iso()
    provider = provider or get_provider()
    with db.connect() as c:
        due = [r[0] for r in c.execute("SELECT company_id FROM crm_links WHERE crm_system=? AND next_retry_at IS NOT NULL "
                                       "AND next_retry_at <= ? ORDER BY next_retry_at", (provider.name, now))]
        flows = []
        for cid in due:
            r = c.execute("SELECT flow_id FROM flow_state WHERE company_id=? ORDER BY active DESC, updated_at DESC LIMIT 1",
                          (cid,)).fetchone()
            if r:
                flows.append(r[0])
    ok = 0
    for fid in flows:
        unavailable = _service_unavailable()
        if sync_flow(fid, provider):
            ok += 1
        elif unavailable is not None:
            link = _link_by_flow(fid, provider.name)
            if link and (link.get("last_error") or "").startswith("paused:"):
                break   # the CRM is paused: don't try the rest this tick
    return ok


def _link_by_flow(flow_id: str, system: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT company_id FROM flow_state WHERE flow_id=?", (flow_id,)).fetchone()
    return _link(r[0], system) if r else None
