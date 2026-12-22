"""HubSpot adapter (CRM v3 objects: companies, contacts, deals, notes). Code only: NOT the default.

Enable with CRM_PROVIDER=hubspot and HUBSPOT_TOKEN=<private app token> (scopes: crm.objects.companies.write,
crm.objects.contacts.write, crm.objects.deals.write). Optional: HUBSPOT_PIPELINE (default "default") and
HUBSPOT_STAGE_MAP, a JSON object mapping our stage names to your pipeline's deal stage ids, e.g.
{"Call booked": "appointmentscheduled"}. Unmapped stages leave the deal stage unchanged.
The token is read at call time, sent only in the Authorization header, and never logged."""
from __future__ import annotations

import json
import os

import httpx

from .base import CRMError, CRMProvider, NotConfigured, run_external, scrub

BASE = "https://api.hubapi.com"
TIMEOUT = 15.0
# HubSpot-defined association type ids (v3/v4).
NOTE_TO_DEAL, NOTE_TO_COMPANY = 214, 190
DEAL_TO_COMPANY, DEAL_TO_CONTACT, CONTACT_TO_COMPANY = 5, 3, 1


class HubSpotCRM(CRMProvider):
    name = "hubspot"

    def __init__(self, token: str | None = None, client: httpx.Client | None = None):
        self._token = token if token is not None else os.getenv("HUBSPOT_TOKEN", "").strip()
        self._client = client
        self.pipeline = os.getenv("HUBSPOT_PIPELINE", "default").strip() or "default"
        try:
            self.stage_map = json.loads(os.getenv("HUBSPOT_STAGE_MAP", "") or "{}")
        except ValueError:
            self.stage_map = {}

    # --- http -------------------------------------------------------------------------------
    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self._token:
            raise NotConfigured("HubSpot is not configured: set HUBSPOT_TOKEN (and CRM_PROVIDER=hubspot)")

        def go():
            client = self._client or httpx.Client(timeout=TIMEOUT)
            try:
                r = client.request(method, BASE + path, json=body,
                                   headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
                r.raise_for_status()
                return r.json() if r.content else {}
            finally:
                if self._client is None:
                    client.close()
        try:
            return run_external(go)
        except httpx.HTTPStatusError as e:   # re-raise without the token anywhere in the text
            raise CRMError(scrub(f"HubSpot {method} {path}: {e.response.status_code} {e.response.text[:200]}",
                                 self._token)) from None

    def _search_one(self, obj: str, prop: str, value: str) -> str | None:
        if not value:
            return None
        res = self._req("POST", f"/crm/v3/objects/{obj}/search",
                        {"filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
                         "limit": 1, "properties": [prop]})
        hits = res.get("results") or []
        return str(hits[0]["id"]) if hits else None

    def _upsert(self, obj: str, record_id: str | None, props: dict, search: tuple[str, str] | None = None) -> str:
        record_id = record_id or (self._search_one(obj, *search) if search else None)
        if record_id:
            self._req("PATCH", f"/crm/v3/objects/{obj}/{record_id}", {"properties": props})
            return str(record_id)
        return str(self._req("POST", f"/crm/v3/objects/{obj}", {"properties": props})["id"])

    def _associate(self, frm: str, frm_id: str, to: str, to_id: str) -> None:
        self._req("PUT", f"/crm/v4/objects/{frm}/{frm_id}/associations/default/{to}/{to_id}")

    # --- mapping (pure, tested) ---------------------------------------------------------------
    @staticmethod
    def company_props(p: dict) -> dict:
        co = p.get("company") or {}
        props = {"name": co.get("name") or "", "domain": co.get("domain") or "",
                 "description": "; ".join(p.get("evidence_summary") or [])[:1000]}
        return {k: v for k, v in props.items() if v not in (None, "")}

    @staticmethod
    def contact_props(p: dict) -> dict:
        poc = p.get("poc") or {}
        first, _, last = (poc.get("name") or "").partition(" ")
        props = {"email": poc.get("email") or "", "firstname": first, "lastname": last, "jobtitle": poc.get("title") or ""}
        return {k: v for k, v in props.items() if v}

    def deal_props(self, p: dict) -> dict:
        co = p.get("company") or {}
        props = {"dealname": f"{co.get('name') or 'Lead'} · Sprinto", "pipeline": self.pipeline,
                 "description": f"Flow {p.get('flow_id')} · owner {p.get('owner')} · score {p.get('score')} "
                                f"({p.get('tier')}) · {p.get('thread_link')}"}
        stage = self.stage_map.get(p.get("stage") or "")
        if stage:
            props["dealstage"] = stage
        return props

    # --- interface ----------------------------------------------------------------------------
    def upsert_company(self, payload: dict, record_id: str | None = None) -> str:
        props = self.company_props(payload)
        return self._upsert("companies", record_id, props, ("domain", props.get("domain", "")) if props.get("domain") else None)

    def upsert_contact(self, payload: dict, company_record_id: str, record_id: str | None = None) -> str | None:
        props = self.contact_props(payload)
        if not props.get("email"):
            return record_id
        cid = self._upsert("contacts", record_id, props, ("email", props["email"]))
        if not record_id:
            self._associate("contacts", cid, "companies", company_record_id)
        return cid

    def set_stage(self, ids: dict, stage: str) -> dict:
        ids = dict(ids)
        props = self.deal_props(self._payload)
        new = not ids.get("deal")
        ids["deal"] = self._upsert("deals", ids.get("deal"), props)
        if new:
            self._associate("deals", ids["deal"], "companies", ids["company"])
            if ids.get("contact"):
                self._associate("deals", ids["deal"], "contacts", ids["contact"])
        return ids

    def add_note(self, ids: dict, text: str) -> None:
        from . import now_dt
        target, type_id = (ids["deal"], NOTE_TO_DEAL) if ids.get("deal") else (ids["company"], NOTE_TO_COMPANY)
        self._req("POST", "/crm/v3/objects/notes", {
            "properties": {"hs_note_body": text, "hs_timestamp": now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")},
            "associations": [{"to": {"id": target},
                              "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": type_id}]}]})

    def link_thread(self, ids: dict, flow_id: str, url: str) -> None:
        pass   # the dashboard link and flow id are written into the deal description in set_stage

    def sync(self, payload: dict, ids: dict | None = None) -> dict:
        self._payload = payload
        return super().sync(payload, ids)
