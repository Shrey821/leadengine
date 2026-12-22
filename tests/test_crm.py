"""CRM tests: local provider + CSV, idempotent sync, backoff, breaker skip, HubSpot/Pipedrive mapping (mocked httpx).
No network: every HTTP call goes to an httpx.MockTransport."""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

import leadengine.flow as flowpkg
from leadengine import config, db
from leadengine.flow.crm import base, get_provider, sync
from leadengine.flow.crm.hubspot import HubSpotCRM
from leadengine.flow.crm.local import LocalCRM, export_csv
from leadengine.flow.crm.pipedrive import PipedriveCRM

EVIDENCE = {"compliance": {"value": "in_progress", "frameworks": ["SOC 2"],
                           "evidence": [{"text": "Our SOC 2 Type II audit is underway", "url": "https://acme.example/security"}]}}


def make_state(flow_id, cid, ctid, state="awaiting_reply", msgs=None, book=None, owner="agent"):
    return {"id": flow_id, "rev": 1, "v": 1,
            "who": {"co": cid, "ct": ctid, "name": "Dana Lee", "tier": "hot"},
            "st": {"state": state, "stage": "", "owner": owner, "goal": "call_booked", "since": "2026-12-20T10:00:00Z",
                   "next_at": None, "next_act": "none", "urgent": False},
            "n": {"fu": [0, 3], "rep": [0, 6], "nudge": [0, 2], "resch": [0, 2], "chg": [0, 3]},
            "slots": {"cols": ["n", "start", "end", "status", "hold"], "rows": []},
            "book": book or {}, "msgs": {"cols": ["i", "dir", "at", "intent", "conf", "sum"], "rows": msgs or []},
            "facts": {"claims": [], "pains": [], "asked": [], "promised": []}, "obj": [], "risk": {"flags": [], "inj": False},
            "crm": {}}


class CRMBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        rid = db.start_run("test")
        self.cid = db.save_company({"name": "Acme", "website": "https://acme.example/", "domain": "acme.example",
                                    "run_id": rid, "status": "qualified", "score": 82, "tier": "Hot", "icp_fit": 1,
                                    "evidence": EVIDENCE})
        db.save_contacts(self.cid, rid, [{"name": "Dana Lee", "title": "Head of Compliance", "tier": 1,
                                          "email": "dana@acme.example", "email_status": "valid", "is_primary": True}])
        with db.connect() as c:
            self.ctid = c.execute("SELECT id FROM contacts WHERE company_id=?", (self.cid,)).fetchone()[0]
        self.fid = "fl_TEST1"
        self.put_state(make_state(self.fid, self.cid, self.ctid,
                                  msgs=[[1, "out", "2026-12-18T05:00:00Z", None, None, "first email, audit angle"]]))

    def tearDown(self):
        config.DB_PATH = self._db
        self.tmp.cleanup()

    def put_state(self, state):
        with db.connect() as c:
            c.execute("INSERT INTO flow_state(flow_id, company_id, contact_id, rev, state_json, state_hash, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(flow_id) DO UPDATE SET state_json=excluded.state_json, "
                      "rev=flow_state.rev+1, updated_at=excluded.updated_at",
                      (state["id"], self.cid, self.ctid, 1, json.dumps(state), "h", "2026-12-18T05:00:00Z", "2026-12-18T05:00:00Z"))

    def link(self, system="local"):
        with db.connect() as c:
            r = c.execute("SELECT * FROM crm_links WHERE company_id=? AND crm_system=?", (self.cid, system)).fetchone()
        return dict(r) if r else None

    def records(self):
        with db.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM crm_records")]


class Counting(LocalCRM):
    def __init__(self, fail=0, exc=RuntimeError):
        self.calls, self.fail, self.exc = 0, fail, exc

    def sync(self, payload, ids=None):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise self.exc("boom")
        return super().sync(payload, ids)


class LocalTests(CRMBase):
    def test_default_provider_is_local(self):
        self.assertIsInstance(get_provider(), LocalCRM)
        self.assertEqual(len(base.STAGES), 10)

    def test_payload_contents(self):
        p = sync.build_payload(self.fid)
        self.assertEqual(p["company"]["name"], "Acme")
        self.assertEqual((p["score"], p["tier"]), (82, "Hot"))
        self.assertEqual(p["poc"]["email"], "dana@acme.example")
        self.assertEqual(p["stage"], "Emailed")
        self.assertTrue(p["thread_link"].endswith("#flow/" + self.fid))
        self.assertTrue(any("SOC 2" in e for e in p["evidence_summary"]))
        self.assertEqual(p["last_message"]["summary"], "first email, audit angle")

    def test_stage_mapping(self):
        st = make_state("x", 1, 1, msgs=[[1, "out", "a", None, None, ""], [2, "in", "b", "question", .9, ""]])
        self.assertEqual(sync.stage_for(st), "Replied")
        self.assertEqual(sync.stage_for(make_state("x", 1, 1, state="booked")), "Call booked")
        self.assertEqual(sync.stage_for(make_state("x", 1, 1, state="handed_to_human")), "Qualified, needs a person")
        explicit = make_state("x", 1, 1); explicit["crm"]["stage"] = "Interested"
        self.assertEqual(sync.stage_for(explicit), "Interested")

    def test_sync_and_csv_export(self):
        self.assertTrue(sync.sync_flow(self.fid))
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["stage"], "Emailed")
        self.assertEqual(recs[0]["flow_id"], self.fid)
        self.assertEqual(len(json.loads(recs[0]["notes_json"])), 1)
        csv_text = export_csv()
        header, row = csv_text.strip().splitlines()[:2]
        self.assertIn("company,domain,stage", header)
        self.assertIn("Acme", row)
        self.assertIn("dana@acme.example", row)
        self.assertEqual(LocalCRM().export_csv(), csv_text)

    def test_idempotent_no_duplicate_calls_or_rows(self):
        prov = Counting()
        self.assertTrue(sync.sync_flow(self.fid, prov))
        self.assertTrue(sync.sync_flow(self.fid, prov))   # same payload hash -> no provider call
        self.assertEqual(prov.calls, 1)
        st = make_state(self.fid, self.cid, self.ctid, state="booked", book={"start": "2026-12-23T12:30:00Z"},
                        msgs=[[1, "out", "2026-12-18T05:00:00Z", None, None, "first"], [2, "in", "2026-12-19T05:00:00Z", "confirm_slot", .97, "picked 1"]])
        self.put_state(st)
        self.assertTrue(sync.sync_flow(self.fid, prov))
        self.assertEqual(prov.calls, 2)
        recs = self.records()
        self.assertEqual(len(recs), 1)                        # updated, not duplicated
        self.assertEqual(recs[0]["stage"], "Call booked")
        self.assertEqual(len(json.loads(recs[0]["notes_json"])), 2)

    def test_failure_backoff_then_retry_creates_no_duplicate(self):
        prov = Counting(fail=2)
        before = datetime.now(timezone.utc)
        self.assertFalse(sync.sync_flow(self.fid, prov))
        l1 = self.link()
        self.assertEqual(l1["attempts"], 1)
        self.assertIn("boom", l1["last_error"])
        d1 = datetime.strptime(l1["next_retry_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - before
        self.assertAlmostEqual(d1.total_seconds(), sync.CRM_BACKOFF_BASE_S, delta=5)
        self.assertEqual(sync.retry_due("2000-01-01T00:00:00Z", prov), 0)   # not due yet: no call
        self.assertEqual(prov.calls, 1)
        self.assertEqual(sync.retry_due("2999-01-01T00:00:00Z", prov), 0)   # due, fails again
        l2 = self.link()
        self.assertEqual(l2["attempts"], 2)
        d2 = datetime.strptime(l2["next_retry_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - before
        self.assertAlmostEqual(d2.total_seconds(), sync.CRM_BACKOFF_BASE_S * 2, delta=5)
        self.assertEqual(sync.retry_due("2999-01-01T00:00:00Z", prov), 1)   # succeeds
        l3 = self.link()
        self.assertEqual((l3["attempts"], l3["last_error"], l3["next_retry_at"]), (0, None, None))
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(sync.retry_due("2999-01-01T00:00:00Z", prov), 0)   # nothing left
        self.assertEqual(prov.calls, 3)

    def test_max_attempts_stops_retrying(self):
        prov = Counting(fail=99)
        with mock.patch.object(sync, "CRM_MAX_ATTEMPTS", 2):
            sync.sync_flow(self.fid, prov)
            sync.retry_due("2999-01-01T00:00:00Z", prov)
        self.assertIsNone(self.link()["next_retry_at"])
        self.assertEqual(sync.retry_due("2999-01-01T00:00:00Z", prov), 0)
        self.assertEqual(prov.calls, 2)

    def test_service_unavailable_skips_quietly(self):
        class ServiceUnavailable(Exception):
            status, retry_at = "open", "2026-12-21T10:00:00Z"
        prov = Counting(fail=1, exc=ServiceUnavailable)
        with mock.patch.object(sync, "_service_unavailable", return_value=ServiceUnavailable):
            self.assertFalse(sync.sync_flow(self.fid, prov))
        link = self.link()
        self.assertEqual(link["attempts"], 0)                 # not counted as a failed attempt
        self.assertTrue(link["last_error"].startswith("paused"))
        self.assertEqual(link["next_retry_at"], "2026-12-21T10:00:00Z")

    def test_never_raises(self):
        self.assertFalse(sync.sync_flow("fl_missing"))
        prov = Counting()
        with mock.patch.object(sync, "build_payload", side_effect=ValueError("bad")):
            self.assertFalse(sync.sync_flow(self.fid, prov))

    def test_not_configured_does_not_retry(self):
        self.assertFalse(sync.sync_flow(self.fid, HubSpotCRM(token="")))
        link = self.link("hubspot")
        self.assertIn("not configured", link["last_error"])
        self.assertIsNone(link["next_retry_at"])
        with self.assertRaises(base.NotConfigured):
            PipedriveCRM(token="").upsert_company(sync.build_payload(self.fid))


def direct(fn, *a, **k):
    return fn(*a, **k)


class HubSpotTests(CRMBase):
    TOKEN = "pat-secret-123"

    def client(self, status=200):
        self.reqs = []

        def handler(req: httpx.Request):
            body = json.loads(req.content) if req.content else None
            self.reqs.append((req.method, req.url.path, body, dict(req.headers)))
            if status != 200:
                return httpx.Response(status, json={"message": "nope"})
            p = req.url.path
            if p.endswith("/search"):
                return httpx.Response(200, json={"results": []})
            if req.method == "POST":
                kind = p.rstrip("/").split("/")[-1]
                return httpx.Response(201, json={"id": {"companies": "c1", "contacts": "p1", "deals": "d1", "notes": "n1"}[kind]})
            return httpx.Response(200, json={"id": "x"})
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_mapping_and_idempotent_ids(self):
        with mock.patch.dict("os.environ", {"HUBSPOT_STAGE_MAP": json.dumps({"Emailed": "appointmentscheduled"})}):
            crm = HubSpotCRM(token=self.TOKEN, client=self.client())
        with mock.patch("leadengine.flow.crm.hubspot.run_external", direct):
            self.assertTrue(sync.sync_flow(self.fid, crm))
            calls = [(m, p) for m, p, *_ in self.reqs]
            self.assertIn(("POST", "/crm/v3/objects/companies"), calls)
            self.assertIn(("POST", "/crm/v3/objects/contacts"), calls)
            self.assertIn(("POST", "/crm/v3/objects/deals"), calls)
            self.assertIn(("PUT", "/crm/v4/objects/contacts/p1/associations/default/companies/c1"), calls)
            self.assertIn(("PUT", "/crm/v4/objects/deals/d1/associations/default/companies/c1"), calls)
            body = {p: b for m, p, b, h in self.reqs if m == "POST"}
            self.assertEqual(body["/crm/v3/objects/companies"]["properties"]["domain"], "acme.example")
            props = body["/crm/v3/objects/contacts"]["properties"]
            self.assertEqual((props["email"], props["firstname"], props["lastname"], props["jobtitle"]),
                             ("dana@acme.example", "Dana", "Lee", "Head of Compliance"))
            deal = body["/crm/v3/objects/deals"]["properties"]
            self.assertEqual(deal["dealstage"], "appointmentscheduled")
            self.assertIn(self.fid, deal["description"])
            note = body["/crm/v3/objects/notes"]
            self.assertEqual(note["associations"][0]["to"]["id"], "d1")
            self.assertEqual(note["associations"][0]["types"][0]["associationTypeId"], 214)
            self.assertIn("#flow/" + self.fid, note["properties"]["hs_note_body"])
            self.assertTrue(all(h["authorization"] == f"Bearer {self.TOKEN}" for *_, h in self.reqs))
            ids = json.loads(self.link("hubspot")["crm_record_id"])
            self.assertEqual((ids["company"], ids["contact"], ids["deal"]), ("c1", "p1", "d1"))
            # state change -> updates by stored id: PATCH, no new company/contact/deal
            self.reqs.clear()
            self.put_state(make_state(self.fid, self.cid, self.ctid, state="interested"))
            self.assertTrue(sync.sync_flow(self.fid, crm))
            calls = [(m, p) for m, p, *_ in self.reqs]
            self.assertIn(("PATCH", "/crm/v3/objects/companies/c1"), calls)
            self.assertIn(("PATCH", "/crm/v3/objects/deals/d1"), calls)
            self.assertFalse([c for c in calls if c[0] == "POST" and not c[1].endswith("/notes")])

    def test_error_never_contains_token(self):
        crm = HubSpotCRM(token=self.TOKEN, client=self.client(status=401))
        with mock.patch("leadengine.flow.crm.hubspot.run_external", direct):
            with self.assertRaises(base.CRMError) as cm:
                crm.upsert_company(sync.build_payload(self.fid))
        self.assertNotIn(self.TOKEN, str(cm.exception))
        self.assertIn("401", str(cm.exception))

    def test_calls_go_through_resilience(self):
        seen = []
        fake = types.ModuleType("leadengine.flow.resilience")
        fake.call = lambda service, fn, *a, **k: (seen.append(service), fn(*a, **k))[1]
        crm = HubSpotCRM(token=self.TOKEN, client=self.client())
        with mock.patch.dict(sys.modules, {"leadengine.flow.resilience": fake}), \
             mock.patch.object(flowpkg, "resilience", fake, create=True):
            crm.upsert_company(sync.build_payload(self.fid))
        self.assertTrue(seen)
        self.assertEqual(set(seen), {"crm"})


class PipedriveTests(CRMBase):
    TOKEN = "pd-secret-456"

    def test_mapping(self):
        reqs = []

        def handler(req):
            body = json.loads(req.content) if req.content else None
            reqs.append((req.method, req.url.path, body, dict(req.headers), str(req.url)))
            if req.url.path.endswith("/search"):
                return httpx.Response(200, json={"success": True, "data": {"items": []}})
            kind = req.url.path.split("/")[-1]
            return httpx.Response(201, json={"success": True, "data": {"id": {"organizations": 11, "persons": 22, "deals": 33, "notes": 44}.get(kind, 1)}})
        with mock.patch.dict("os.environ", {"PIPEDRIVE_STAGE_MAP": json.dumps({"Emailed": 3})}):
            crm = PipedriveCRM(token=self.TOKEN, client=httpx.Client(transport=httpx.MockTransport(handler)))
        with mock.patch("leadengine.flow.crm.pipedrive.run_external", direct):
            self.assertTrue(sync.sync_flow(self.fid, crm))
        posts = {p.split("/")[-1]: b for m, p, b, h, u in reqs if m == "POST"}
        self.assertEqual(posts["organizations"], {"name": "Acme"})
        self.assertEqual(posts["persons"]["email"][0]["value"], "dana@acme.example")
        self.assertEqual(posts["persons"]["org_id"], 11)
        self.assertEqual((posts["deals"]["org_id"], posts["deals"]["person_id"], posts["deals"]["stage_id"]), (11, 22, 3))
        self.assertEqual(posts["notes"]["deal_id"], 33)
        self.assertTrue(all(r[3]["x-api-token"] == self.TOKEN for r in reqs))
        self.assertFalse(any(self.TOKEN in r[4] for r in reqs))   # never in the URL
        ids = json.loads(self.link("pipedrive")["crm_record_id"])
        self.assertEqual((ids["company"], ids["contact"], ids["deal"]), ("11", "22", "33"))


if __name__ == "__main__":
    unittest.main()


class MirrorTests(CRMBase):
    def test_outside_crm_failure_still_records_locally(self):
        from leadengine.flow.crm.base import NotConfigured

        class Unconfigured(LocalCRM):
            name = "zoho"

            def sync(self, payload, ids=None):
                raise NotConfigured("Zoho is not configured")

        self.assertFalse(sync.sync_flow(self.fid, Unconfigured()))
        self.assertEqual(len(self.records()), 1)                  # dashboard + CSV still have the lead
        self.assertIsNone(self.link("zoho")["next_retry_at"])     # no retry loop until it's configured
