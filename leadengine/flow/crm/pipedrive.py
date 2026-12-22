"""Pipedrive adapter (API v1: organizations, persons, deals, notes). Code only: NOT the default.

Enable with CRM_PROVIDER=pipedrive and PIPEDRIVE_TOKEN=<personal API token>. Optional: PIPEDRIVE_DOMAIN
(your company subdomain, e.g. "acme" for acme.pipedrive.com; default api.pipedrive.com) and
PIPEDRIVE_STAGE_MAP, a JSON object mapping our stage names to Pipedrive stage ids, e.g. {"Call booked": 3}.
Unmapped stages leave the deal stage unchanged. The token goes in the x-api-token header (never in the
URL, so it cannot leak through an error message or a log line)."""
from __future__ import annotations

import json
import os

import httpx

from .base import CRMError, CRMProvider, NotConfigured, run_external, scrub

TIMEOUT = 15.0


class PipedriveCRM(CRMProvider):
    name = "pipedrive"

    def __init__(self, token: str | None = None, client: httpx.Client | None = None):
        self._token = token if token is not None else os.getenv("PIPEDRIVE_TOKEN", "").strip()
        self._client = client
        dom = os.getenv("PIPEDRIVE_DOMAIN", "").strip()
        self.base = f"https://{dom}.pipedrive.com/api/v1" if dom else "https://api.pipedrive.com/v1"
        try:
            self.stage_map = json.loads(os.getenv("PIPEDRIVE_STAGE_MAP", "") or "{}")
        except ValueError:
            self.stage_map = {}

    def _req(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
        if not self._token:
            raise NotConfigured("Pipedrive is not configured: set PIPEDRIVE_TOKEN (and CRM_PROVIDER=pipedrive)")

        def go():
            client = self._client or httpx.Client(timeout=TIMEOUT)
            try:
                r = client.request(method, self.base + path, json=body, params=params,
                                   headers={"x-api-token": self._token, "Content-Type": "application/json"})
                r.raise_for_status()
                return r.json() if r.content else {}
            finally:
                if self._client is None:
                    client.close()
        try:
            res = run_external(go)
        except httpx.HTTPStatusError as e:
            raise CRMError(scrub(f"Pipedrive {method} {path}: {e.response.status_code} {e.response.text[:200]}",
                                 self._token)) from None
        if isinstance(res, dict) and res.get("success") is False:
            raise CRMError(scrub(f"Pipedrive {method} {path}: {res.get('error')}", self._token))
        return res.get("data") if isinstance(res, dict) and "data" in res else res

    def _search(self, kind: str, term: str, field: str) -> str | None:
        if not term:
            return None
        data = self._req("GET", f"/{kind}/search", params={"term": term, "fields": field, "exact_match": "true", "limit": 1})
        items = (data or {}).get("items") or []
        return str(items[0]["item"]["id"]) if items else None

    def _upsert(self, kind: str, record_id: str | None, body: dict) -> str:
        if record_id:
            self._req("PUT", f"/{kind}/{record_id}", body)
            return str(record_id)
        return str(self._req("POST", f"/{kind}", body)["id"])

    # --- mapping (pure, tested) ---------------------------------------------------------------
    @staticmethod
    def org_body(p: dict) -> dict:
        return {"name": (p.get("company") or {}).get("name") or "Unknown company"}

    @staticmethod
    def person_body(p: dict, org_id: str | None) -> dict:
        poc = p.get("poc") or {}
        body = {"name": poc.get("name") or poc.get("email") or "Unknown"}
        if poc.get("email"):
            body["email"] = [{"value": poc["email"], "primary": True, "label": "work"}]
        if org_id:
            body["org_id"] = int(org_id)
        return body

    def deal_body(self, p: dict, ids: dict) -> dict:
        body = {"title": f"{(p.get('company') or {}).get('name') or 'Lead'} · Sprinto", "org_id": int(ids["company"])}
        if ids.get("contact"):
            body["person_id"] = int(ids["contact"])
        stage = self.stage_map.get(p.get("stage") or "")
        if stage:
            body["stage_id"] = int(stage)
        return body

    # --- interface ----------------------------------------------------------------------------
    def upsert_company(self, payload: dict, record_id: str | None = None) -> str:
        body = self.org_body(payload)
        record_id = record_id or self._search("organizations", body["name"], "name")
        return self._upsert("organizations", record_id, body)

    def upsert_contact(self, payload: dict, company_record_id: str, record_id: str | None = None) -> str | None:
        email = (payload.get("poc") or {}).get("email") or ""
        record_id = record_id or self._search("persons", email, "email")
        return self._upsert("persons", record_id, self.person_body(payload, company_record_id))

    def set_stage(self, ids: dict, stage: str) -> dict:
        ids = dict(ids)
        ids["deal"] = self._upsert("deals", ids.get("deal"), self.deal_body(self._payload, ids))
        return ids

    def add_note(self, ids: dict, text: str) -> None:
        body = {"content": text.replace("\n", "<br>")}
        if ids.get("deal"):
            body["deal_id"] = int(ids["deal"])
        else:
            body["org_id"] = int(ids["company"])
        self._req("POST", "/notes", body)

    def link_thread(self, ids: dict, flow_id: str, url: str) -> None:
        pass   # the dashboard link is in every note (base.note_text)

    def sync(self, payload: dict, ids: dict | None = None) -> dict:
        self._payload = payload
        return super().sync(payload, ids)
