"""Zoho CRM adapter: mapping, idempotent upserts, token refresh, auth failures, record-level errors.
No network: Zoho's accounts and API servers are an httpx.MockTransport."""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

from leadengine.flow.crm import base, get_provider, sync, zoho
from leadengine.flow.crm.zoho import ZohoCRM
from tests.test_crm import CRMBase, make_state

CID, SECRET, REFRESH = "1000.TESTCLIENT", "test-secret-999", "1000.refresh-xyz"


def direct(fn, *a, **k):
    return fn(*a, **k)


class FakeZoho:
    """Records every request. Upserts return ids per module; PUT echoes success."""

    def __init__(self, api_401_once=False, token_error=None, put_error=None, upsert_error=None):
        self.reqs, self.tokens_issued = [], 0
        self.api_401_once, self.token_error = api_401_once, token_error
        self.put_error, self.upsert_error = put_error, upsert_error

    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/v2/token":
            self.reqs.append(("TOKEN", req.url.path, dict(httpx.QueryParams(req.content.decode())), dict(req.headers)))
            if self.token_error:
                return httpx.Response(200, json={"error": self.token_error})
            self.tokens_issued += 1
            return httpx.Response(200, json={"access_token": f"AT{self.tokens_issued}", "expires_in": 3600})
        body = json.loads(req.content) if req.content else None
        self.reqs.append((req.method, req.url.path, body, dict(req.headers)))
        if self.api_401_once:
            self.api_401_once = False
            return httpx.Response(401, json={"code": "INVALID_TOKEN"})
        parts = req.url.path.split("/")          # /crm/v7/<Module>[/upsert | /<id>/Notes]
        module = parts[3]
        if req.method == "PUT" and self.put_error:
            return httpx.Response(202, json={"data": [self.put_error]})
        if parts[-1] == "upsert" and self.upsert_error:
            return httpx.Response(202, json={"data": [self.upsert_error]})
        rid = {"Accounts": "a1", "Contacts": "c1", "Deals": "d1"}.get(module, "n1")
        if parts[-1] == "Notes":
            rid = "n1"
        return httpx.Response(201, json={"data": [{"code": "SUCCESS", "status": "success",
                                                   "details": {"id": rid}, "message": "ok"}]})


class ZohoTests(CRMBase):
    def setUp(self):
        super().setUp()
        zoho._tokens.clear()
        env = {"ZOHO_ACCOUNTS_URL": "https://accounts.zoho.in", "ZOHO_API_DOMAIN": "https://www.zohoapis.in",
               "ZOHO_STAGE_MAP": "", "ZOHO_PIPELINE": "Lead Engine", "ZOHO_FIELD_ICP_SCORE": "ICP_Score",
               "ZOHO_FIELD_ICP_TIER": "ICP_Tier", "ZOHO_FIELD_FLOW_ID": "Lead_Engine_Flow_ID"}
        self._env = mock.patch.dict("os.environ", env)
        self._env.start()
        self._direct = mock.patch("leadengine.flow.crm.zoho.run_external", direct)
        self._direct.start()

    def tearDown(self):
        self._direct.stop()
        self._env.stop()
        zoho._tokens.clear()
        super().tearDown()

    def crm(self, fake: FakeZoho, **kw) -> ZohoCRM:
        return ZohoCRM(client_id=CID, client_secret=SECRET, refresh_token=REFRESH,
                       client=httpx.Client(transport=httpx.MockTransport(fake.handler)), **kw)

    def api(self, fake):
        return [(m, p, b) for m, p, b, _ in fake.reqs if m != "TOKEN"]

    def test_provider_is_registered(self):
        self.assertIsInstance(get_provider("zoho"), ZohoCRM)

    def test_mapping_and_idempotent_ids(self):
        fake = FakeZoho()
        crm = self.crm(fake)
        self.assertTrue(sync.sync_flow(self.fid, crm))
        calls = {(m, p): b for m, p, b in self.api(fake)}
        acc = calls[("POST", "/crm/v7/Accounts/upsert")]
        self.assertEqual(acc["duplicate_check_fields"], ["Account_Name"])
        self.assertEqual(acc["data"][0]["Account_Name"], "Acme")
        self.assertEqual(acc["data"][0]["Website"], "https://acme.example/")
        self.assertEqual((acc["data"][0]["ICP_Score"], acc["data"][0]["ICP_Tier"]), (82, "Hot"))
        con = calls[("POST", "/crm/v7/Contacts/upsert")]["data"][0]
        self.assertEqual((con["First_Name"], con["Last_Name"], con["Email"], con["Title"], con["Account_Name"]),
                         ("Dana", "Lee", "dana@acme.example", "Head of Compliance", {"id": "a1"}))
        deal = calls[("POST", "/crm/v7/Deals/upsert")]["data"][0]
        self.assertEqual(deal["Stage"], "Emailed")                    # no map: our stage names as-is
        self.assertEqual(deal["Pipeline"], "Lead Engine")
        self.assertEqual((deal["Account_Name"], deal["Contact_Name"]), ({"id": "a1"}, {"id": "c1"}))
        self.assertEqual(deal["Lead_Engine_Flow_ID"], self.fid)
        self.assertRegex(deal["Closing_Date"], r"^\d{4}-\d{2}-\d{2}$")
        note = calls[("POST", "/crm/v7/Deals/d1/Notes")]["data"][0]
        self.assertIn("#flow/" + self.fid, note["Note_Content"])
        # every API call carries the access token, never the secret or refresh token
        for m, p, b, h in fake.reqs:
            if m != "TOKEN":
                self.assertEqual(h["authorization"], "Zoho-oauthtoken AT1")
        self.assertEqual(fake.tokens_issued, 1)                       # cached across calls
        ids = json.loads(self.link("zoho")["crm_record_id"])
        self.assertEqual((ids["company"], ids["contact"], ids["deal"]), ("a1", "c1", "d1"))

        # a later state change updates by stored id: PUT, no new upserts, no Closing_Date reset
        fake.reqs.clear()
        self.put_state(make_state(self.fid, self.cid, self.ctid, state="interested"))
        self.assertTrue(sync.sync_flow(self.fid, crm))
        calls = [(m, p) for m, p, _ in self.api(fake)]
        self.assertIn(("PUT", "/crm/v7/Deals"), calls)
        self.assertFalse([c for c in calls if c[1].endswith("/upsert")])
        deal = next(b for m, p, b in self.api(fake) if (m, p) == ("PUT", "/crm/v7/Deals"))["data"][0]
        self.assertEqual((deal["id"], deal["Stage"]), ("d1", "Interested"))
        self.assertNotIn("Closing_Date", deal)

    def test_stage_map(self):
        with mock.patch.dict("os.environ", {"ZOHO_STAGE_MAP": json.dumps({"New lead": "Qualification",
                                                                          "Interested": "Needs Analysis"})}):
            crm = self.crm(FakeZoho())
        self.assertEqual(crm.zoho_stage("Interested", creating=False), "Needs Analysis")
        self.assertIsNone(crm.zoho_stage("Emailed", creating=False))              # unmapped: leave the deal alone
        self.assertEqual(crm.zoho_stage("Emailed", creating=True), "Qualification")  # a new deal needs a stage

    def test_single_word_name_fills_last_name(self):
        rec = ZohoCRM.contact_record({"poc": {"name": "Dana", "email": "dana@acme.example"}}, "a1")
        self.assertEqual((rec["First_Name"], rec["Last_Name"]), ("", "Dana"))

    def test_expired_access_token_is_refreshed_once(self):
        fake = FakeZoho(api_401_once=True)
        self.crm(fake).upsert_company(sync.build_payload(self.fid))
        self.assertEqual(fake.tokens_issued, 2)
        hdrs = [h["authorization"] for m, p, b, h in fake.reqs if m != "TOKEN"]
        self.assertEqual(hdrs, ["Zoho-oauthtoken AT1", "Zoho-oauthtoken AT2"])

    def test_revoked_refresh_token_is_an_auth_error_without_secrets(self):
        fake = FakeZoho(token_error="invalid_code")
        with self.assertRaises(base.CRMError) as cm:
            self.crm(fake).upsert_company(sync.build_payload(self.fid))
        msg = str(cm.exception)
        self.assertIn("authorization expired or revoked", msg)
        for s in (SECRET, REFRESH):
            self.assertNotIn(s, msg)
        from leadengine.flow import resilience
        self.assertEqual(resilience.classify_error(cm.exception), "auth")   # no retry storm

    def test_record_level_error_is_raised(self):
        fake = FakeZoho(upsert_error={"code": "MANDATORY_NOT_FOUND", "status": "error",
                                      "message": "required field not found", "details": {"api_name": "Stage"}})
        with self.assertRaises(base.CRMError) as cm:
            self.crm(fake).upsert_company(sync.build_payload(self.fid))
        self.assertIn("MANDATORY_NOT_FOUND", str(cm.exception))

    def test_deleted_record_is_recreated(self):
        fake = FakeZoho(put_error={"code": "INVALID_DATA", "status": "error", "message": "the id given seems to be invalid",
                                   "details": {"api_name": "id"}})
        rid = self.crm(fake).upsert_company(sync.build_payload(self.fid), record_id="gone")
        self.assertEqual(rid, "a1")
        self.assertEqual([(m, p) for m, p, _ in self.api(fake)],
                         [("PUT", "/crm/v7/Accounts"), ("POST", "/crm/v7/Accounts/upsert")])

    def test_not_configured_does_not_retry(self):
        crm = ZohoCRM(client_id=CID, client_secret=SECRET, refresh_token="")
        self.assertFalse(sync.sync_flow(self.fid, crm))
        link = self.link("zoho")
        self.assertIn("not configured", link["last_error"])
        self.assertIsNone(link["next_retry_at"])
        self.assertNotIn(SECRET, link["last_error"])


if __name__ == "__main__":
    unittest.main()
