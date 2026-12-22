"""Local CRM: one crm_records row per company, plus a CSV export for the dashboard button."""
from __future__ import annotations

import csv
import io
import json

from ... import db
from . import now_iso
from .base import CRMProvider


class LocalCRM(CRMProvider):
    name = "local"

    def upsert_company(self, payload: dict, record_id: str | None = None) -> str:
        cid = payload["company"]["id"]
        with db.connect() as c:
            c.execute("INSERT INTO crm_records(company_id, flow_id, payload_json, updated_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(company_id) DO UPDATE SET flow_id=excluded.flow_id, "
                      "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                      (cid, payload.get("flow_id"), json.dumps(payload, sort_keys=True), now_iso()))
            return str(c.execute("SELECT id FROM crm_records WHERE company_id=?", (cid,)).fetchone()[0])

    def upsert_contact(self, payload: dict, company_record_id: str, record_id: str | None = None) -> str | None:
        return company_record_id   # the POC lives inside the company record's payload

    def set_stage(self, ids: dict, stage: str) -> dict:
        with db.connect() as c:
            c.execute("UPDATE crm_records SET stage=?, updated_at=? WHERE id=?", (stage, now_iso(), int(ids["company"])))
        return ids

    def add_note(self, ids: dict, text: str) -> None:
        with db.connect() as c:
            r = c.execute("SELECT notes_json FROM crm_records WHERE id=?", (int(ids["company"]),)).fetchone()
            notes = json.loads((r[0] if r else None) or "[]")
            notes.append({"at": now_iso(), "text": text})
            c.execute("UPDATE crm_records SET notes_json=? WHERE id=?", (json.dumps(notes[-50:]), int(ids["company"])))

    def link_thread(self, ids: dict, flow_id: str, url: str) -> None:
        with db.connect() as c:
            c.execute("UPDATE crm_records SET flow_id=? WHERE id=?", (flow_id, int(ids["company"])))


CSV_COLUMNS = ["company_id", "company", "domain", "stage", "score", "tier", "poc_name", "poc_title", "poc_email",
               "owner", "state", "call_time", "last_message", "evidence", "thread_link", "flow_id", "notes",
               "updated_at"]


def export_csv() -> str:
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM crm_records ORDER BY updated_at DESC, id DESC")]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in rows:
        p = json.loads(r.get("payload_json") or "{}")
        co, poc, lm = p.get("company") or {}, p.get("poc") or {}, p.get("last_message") or {}
        w.writerow([r["company_id"], co.get("name", ""), co.get("domain", ""), r.get("stage") or p.get("stage", ""),
                    p.get("score", ""), p.get("tier", ""), poc.get("name", ""), poc.get("title", ""),
                    poc.get("email", ""), p.get("owner", ""), p.get("state", ""), p.get("call_time") or "",
                    lm.get("summary", ""), "; ".join(p.get("evidence_summary") or []), p.get("thread_link", ""),
                    r.get("flow_id") or "", len(json.loads(r.get("notes_json") or "[]")), r.get("updated_at") or ""])
    return buf.getvalue()


# Method form, as the brief names it (LocalCRM().export_csv()).
LocalCRM.export_csv = staticmethod(export_csv)
