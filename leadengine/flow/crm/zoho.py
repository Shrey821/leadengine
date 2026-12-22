"""Zoho CRM adapter (Accounts, Contacts, Deals, Notes) over the Zoho CRM REST API. Not the default.

Enable with CRM_PROVIDER=zoho. Settings (.env):
  ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET   the Self Client from https://api-console.zoho.<dc>   (secret)
  ZOHO_REFRESH_TOKEN                   from `python -m leadengine.flow.crm.zoho auth`         (secret)
  ZOHO_ACCOUNTS_URL                    https://accounts.zoho.<dc>   (dc = in, com, eu, com.au, jp, ...)
  ZOHO_API_DOMAIN                      https://www.zohoapis.<dc>
  ZOHO_API_VERSION                     default v7
  ZOHO_PIPELINE                        Deals pipeline name (empty = the org's default pipeline)
  ZOHO_STAGE_MAP                       JSON: our stage -> Zoho stage name. Empty = our stage names are used as-is
                                       (create those stages in Zoho). With a map, unmapped stages leave the deal alone.
  ZOHO_FIELD_ICP_SCORE / ZOHO_FIELD_ICP_TIER / ZOHO_FIELD_FLOW_ID
                                       optional API names of custom fields (Accounts score/tier, Deals flow id)

Self Client scopes: ZohoCRM.modules.accounts.ALL, ZohoCRM.modules.contacts.ALL, ZohoCRM.modules.deals.ALL,
ZohoCRM.modules.notes.ALL, ZohoCRM.settings.READ, ZohoCRM.users.READ, ZohoCRM.org.READ

Records are written with Zoho's upsert (duplicate check: Account_Name, Email, Deal_Name) the first time and
updated by stored id afterwards, so retries never create duplicates. The access token is refreshed from the
refresh token and kept in memory only. No secret is ever logged, stored in the database or put in an error.

  python -m leadengine.flow.crm.zoho auth    swap a grant code for a refresh token (saved to .env)
  python -m leadengine.flow.crm.zoho check   test the connection and list the Deals pipelines and stages
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import timedelta

import httpx

from .base import CRMError, CRMProvider, NotConfigured, run_external, scrub

TIMEOUT = 20.0
REAUTH = "run `python -m leadengine.flow.crm.zoho auth`"
_tokens: dict[str, tuple[str, float]] = {}   # client id -> (access token, expires at); memory only
_lock = threading.Lock()


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


class ZohoCRM(CRMProvider):
    name = "zoho"

    def __init__(self, client_id: str | None = None, client_secret: str | None = None,
                 refresh_token: str | None = None, client: httpx.Client | None = None):
        self._cid = client_id if client_id is not None else _env("ZOHO_CLIENT_ID")
        self._secret = client_secret if client_secret is not None else _env("ZOHO_CLIENT_SECRET")
        self._refresh = refresh_token if refresh_token is not None else _env("ZOHO_REFRESH_TOKEN")
        self._client = client
        self.accounts_url = (_env("ZOHO_ACCOUNTS_URL") or "https://accounts.zoho.com").rstrip("/")
        self.api_base = (_env("ZOHO_API_DOMAIN") or "https://www.zohoapis.com").rstrip("/") + \
            f"/crm/{_env('ZOHO_API_VERSION') or 'v7'}"
        self.pipeline = _env("ZOHO_PIPELINE")
        try:
            self.stage_map = json.loads(_env("ZOHO_STAGE_MAP") or "{}")
        except ValueError:
            self.stage_map = {}
        self.f_score, self.f_tier, self.f_flow = (_env("ZOHO_FIELD_ICP_SCORE"), _env("ZOHO_FIELD_ICP_TIER"),
                                                  _env("ZOHO_FIELD_FLOW_ID"))
        self._payload: dict = {}

    # --- auth -------------------------------------------------------------------------------------
    def _secrets(self) -> tuple[str, ...]:
        return (self._secret, self._refresh, (_tokens.get(self._cid) or ("",))[0])

    def _check_configured(self) -> None:
        missing = [n for n, v in (("ZOHO_CLIENT_ID", self._cid), ("ZOHO_CLIENT_SECRET", self._secret),
                                  ("ZOHO_REFRESH_TOKEN", self._refresh)) if not v]
        if missing:
            raise NotConfigured(f"Zoho is not configured: set {', '.join(missing)} (and CRM_PROVIDER=zoho); "
                                f"for the refresh token {REAUTH}")

    def _access_token(self, client: httpx.Client, force: bool = False) -> str:
        with _lock:
            tok = _tokens.get(self._cid)
            if tok and not force and tok[1] > time.time():
                return tok[0]
            r = client.post(f"{self.accounts_url}/oauth/v2/token", data={
                "grant_type": "refresh_token", "client_id": self._cid, "client_secret": self._secret,
                "refresh_token": self._refresh})
            try:
                data = r.json()
            except ValueError:
                data = {}
            if r.status_code >= 500:
                r.raise_for_status()
            if "access_token" not in data:
                # Zoho answers 200 with {"error": "invalid_code"} for a revoked or wrong refresh token.
                # The wording below is classified as an auth failure by flow.resilience (no retry storm).
                raise CRMError(f"Zoho authorization expired or revoked ({data.get('error') or r.status_code}): {REAUTH}")
            _tokens[self._cid] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 120)
            return data["access_token"]

    # --- http -------------------------------------------------------------------------------------
    def _req(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
        self._check_configured()

        def go():
            client = self._client or httpx.Client(timeout=TIMEOUT)
            try:
                r = None
                for attempt in (0, 1):
                    auth = {"Authorization": f"Zoho-oauthtoken {self._access_token(client, force=attempt == 1)}"}
                    r = client.request(method, self.api_base + path, json=body, params=params, headers=auth)
                    if r.status_code != 401:
                        break   # 401 INVALID_TOKEN: the access token expired early; refresh once and retry
                r.raise_for_status()
                return r.json() if r.content else {}
            finally:
                if self._client is None:
                    client.close()
        try:
            return run_external(go)
        except httpx.HTTPStatusError as e:   # re-raise without any secret in the text
            raise CRMError(scrub(f"Zoho {method} {path}: {e.response.status_code} {e.response.text[:200]}",
                                 *self._secrets())) from None
        except CRMError as e:
            raise CRMError(scrub(str(e), *self._secrets())) from None

    @staticmethod
    def _result(res: dict, what: str) -> dict:
        """Zoho reports record-level failures inside a 200/201/202 body: data[0].status == 'error'."""
        row = (res.get("data") or [{}])[0]
        if row.get("status") != "success":
            raise CRMError(f"Zoho {what}: {row.get('code')} {row.get('message')} {json.dumps(row.get('details') or {})[:200]}")
        return row

    def _write(self, module: str, record: dict, record_id: str | None, dup_field: str) -> str:
        record = {k: v for k, v in record.items() if v not in (None, "")}
        if record_id:
            try:
                self._result(self._req("PUT", f"/{module}", {"data": [{**record, "id": record_id}]}), f"update {module}")
                return str(record_id)
            except CRMError as e:
                if "INVALID_DATA" not in str(e) or '"api_name": "id"' not in str(e):
                    raise
                # The stored record was deleted in Zoho: fall through and upsert a fresh one.
        res = self._req("POST", f"/{module}/upsert", {"data": [record], "duplicate_check_fields": [dup_field]})
        return str(self._result(res, f"upsert {module}")["details"]["id"])

    # --- mapping (pure, tested) -------------------------------------------------------------------
    @staticmethod
    def label() -> str:
        """Records synced from the dummy dataset are marked so they never mix with real leads in Zoho."""
        try:
            from ... import dataset
            return "[Demo] " if dataset.is_dummy() else ""
        except Exception:   # noqa: BLE001
            return ""

    def account_record(self, p: dict) -> dict:
        co = p.get("company") or {}
        website = co.get("website") or (f"https://{co['domain']}" if co.get("domain") else "")
        rec = {"Account_Name": self.label() + (co.get("name") or "Unnamed company"), "Website": website,
               "Description": "; ".join(p.get("evidence_summary") or [])[:2000]}
        if self.f_score and p.get("score") is not None:
            rec[self.f_score] = p["score"]
        if self.f_tier and p.get("tier"):
            rec[self.f_tier] = str(p["tier"]).capitalize()
        return rec

    @staticmethod
    def contact_record(p: dict, account_id: str) -> dict:
        poc = p.get("poc") or {}
        first, _, last = (poc.get("name") or "").strip().partition(" ")
        if not last:   # Last_Name is mandatory in Zoho
            first, last = "", first or (poc.get("email") or "Contact").split("@")[0]
        return {"First_Name": first, "Last_Name": last, "Email": poc.get("email") or "",
                "Title": poc.get("title") or "", "Account_Name": {"id": account_id}}

    def zoho_stage(self, stage: str | None, creating: bool) -> str | None:
        if not self.stage_map:
            return stage or ("New lead" if creating else None)
        mapped = self.stage_map.get(stage or "")
        if mapped or not creating:
            return mapped
        return self.stage_map.get("New lead") or next(iter(self.stage_map.values()), None)

    def deal_record(self, p: dict, ids: dict, creating: bool) -> dict:
        from . import now_dt
        co = p.get("company") or {}
        rec = {"Deal_Name": f"{self.label()}{co.get('name') or 'Lead'} · Sprinto",
               "Account_Name": {"id": ids["company"]},
               "Description": f"Flow {p.get('flow_id')} · owner {p.get('owner')} · score {p.get('score')} "
                              f"({p.get('tier')}) · {p.get('thread_link')}"}
        stage = self.zoho_stage(p.get("stage"), creating)
        if stage:
            rec["Stage"] = stage
        if ids.get("contact"):
            rec["Contact_Name"] = {"id": ids["contact"]}
        if self.pipeline:
            rec["Pipeline"] = self.pipeline
        if self.f_flow:
            rec[self.f_flow] = p.get("flow_id")
        if creating:   # Closing_Date is mandatory on new deals
            rec["Closing_Date"] = (now_dt() + timedelta(days=30)).strftime("%Y-%m-%d")
        return rec

    # --- interface --------------------------------------------------------------------------------
    def upsert_company(self, payload: dict, record_id: str | None = None) -> str:
        return self._write("Accounts", self.account_record(payload), record_id, "Account_Name")

    def upsert_contact(self, payload: dict, company_record_id: str, record_id: str | None = None) -> str | None:
        rec = self.contact_record(payload, company_record_id)
        if not rec["Email"]:
            return record_id
        return self._write("Contacts", rec, record_id, "Email")

    def set_stage(self, ids: dict, stage: str) -> dict:
        ids = dict(ids)
        creating = not ids.get("deal")
        ids["deal"] = self._write("Deals", self.deal_record(self._payload, ids, creating), ids.get("deal"), "Deal_Name")
        return ids

    def add_note(self, ids: dict, text: str) -> None:
        module, rid = ("Deals", ids["deal"]) if ids.get("deal") else ("Accounts", ids["company"])
        self._result(self._req("POST", f"/{module}/{rid}/Notes",
                               {"data": [{"Note_Title": "Lead engine update", "Note_Content": text[:30000]}]}), "add note")

    def link_thread(self, ids: dict, flow_id: str, url: str) -> None:
        pass   # the flow id and dashboard link are written into the deal description in set_stage

    def sync(self, payload: dict, ids: dict | None = None) -> dict:
        self._payload = payload
        return super().sync(payload, ids)

    # --- setup helpers ----------------------------------------------------------------------------
    def check(self) -> dict:
        """Org name and the Deals Pipeline / Stage values (needs ZohoCRM.org.READ and settings.READ)."""
        org = (self._req("GET", "/org").get("org") or [{}])[0]
        fields = self._req("GET", "/settings/fields", params={"module": "Deals"}).get("fields") or []
        pick = {f.get("api_name"): [v.get("display_value") for v in f.get("pick_list_values") or []]
                for f in fields if f.get("api_name") in ("Stage", "Pipeline")}
        return {"org": org.get("company_name"), "stages": pick.get("Stage", []), "pipelines": pick.get("Pipeline", [])}


# --- command line: one-time auth + connection check ---------------------------------------------------
def _env_path():
    from ... import config
    return config.ROOT / ".env"


def authorize() -> None:
    """Swap a Self Client grant code for a refresh token and append it to .env (never printed)."""
    import getpass
    path = _env_path()
    crm = ZohoCRM()
    if not (crm._cid and crm._secret):
        raise SystemExit("Set ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET in .env first.")
    if _env("ZOHO_REFRESH_TOKEN"):
        raise SystemExit("ZOHO_REFRESH_TOKEN is already set. Delete that line in .env first to replace it.")
    print(f"Accounts server: {crm.accounts_url}")
    code = getpass.getpass("Paste the Zoho grant code (hidden): ").strip()
    r = httpx.post(f"{crm.accounts_url}/oauth/v2/token", timeout=TIMEOUT, data={
        "grant_type": "authorization_code", "client_id": crm._cid, "client_secret": crm._secret, "code": code})
    try:
        data = r.json()
    except ValueError:
        data = {}
    if "refresh_token" not in data:
        raise SystemExit(f"Zoho refused the code: {data.get('error') or f'HTTP {r.status_code}'}. "
                         "invalid_code = expired or already used: generate a new one and run this within its time limit.")
    lines = [f"ZOHO_REFRESH_TOKEN={data['refresh_token']}"]
    if data.get("api_domain") and not _env("ZOHO_API_DOMAIN"):
        lines.append(f"ZOHO_API_DOMAIN={data['api_domain']}")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    path.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    os.environ["ZOHO_REFRESH_TOKEN"] = data["refresh_token"]
    print("Refresh token saved to .env.")
    check()


def check() -> None:
    try:
        info = ZohoCRM().check()
    except CRMError as e:
        raise SystemExit(f"Zoho check failed: {e}")
    print(f"Connected to Zoho CRM org: {info['org']}")
    print(f"Deal pipelines: {', '.join(filter(None, info['pipelines'])) or '(single default pipeline)'}")
    print(f"Deal stages:    {', '.join(filter(None, info['stages']))}")
    from .base import STAGES
    missing = [s for s in STAGES if s not in info["stages"]]
    if missing and not _env("ZOHO_STAGE_MAP"):
        print("Not in Zoho yet (create them, or set ZOHO_STAGE_MAP): " + " | ".join(missing))


if __name__ == "__main__":
    import sys
    from ... import config, db  # noqa: F401  (loads .env)
    db.init()   # adds any missing tables (service_health, ...); existing data is never touched
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "auth":
        authorize()
    elif cmd == "check":
        check()
    else:
        print("Usage: python -m leadengine.flow.crm.zoho auth | check")
