"""Flow API tests: the router on a bare FastAPI app, a temp DB with fixture rows inserted by SQL.
Actions that need other agents' modules are tested both ways: module missing -> clean 503, and with a fake."""
from __future__ import annotations

import json
import tempfile
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

from fastapi import FastAPI

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from leadengine import config, db
from leadengine.flow import api

T0 = "2026-12-18T05:00:00Z"


def state(fid, cid, ctid, st, owner="agent", urgent=False, next_act="none", next_at=None, book=None):
    return {"id": fid, "rev": 2, "v": 1, "who": {"co": cid, "ct": ctid, "name": "Dana Lee", "tier": "hot"},
            "st": {"state": st, "stage": "", "owner": owner, "goal": "call_booked", "since": T0, "next_at": next_at,
                   "next_act": next_act, "urgent": urgent},
            "n": {"fu": [1, 3], "rep": [0, 6], "nudge": [0, 2], "resch": [0, 2], "chg": [0, 3]},
            "slots": {"cols": ["n", "start", "end", "status", "hold"], "rows": [[1, "2026-12-23T12:30Z", "2026-12-23T12:50Z", "offered", None]]},
            "book": book or {}, "msgs": {"cols": ["i", "dir", "at", "intent", "conf", "sum"],
                                         "rows": [[1, "out", T0, None, None, "first email"]]},
            "facts": {"claims": ["compliance"], "pains": [], "asked": [], "promised": []},
            "obj": [{"t": "has_tool", "n": 1, "done": True}], "risk": {"flags": [], "inj": False}, "crm": {}}


def fake_module(**fns):
    m = types.ModuleType("fake")
    for k, v in fns.items():
        setattr(m, k, v)
    return m


class ApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        app = FastAPI()
        app.include_router(api.router)
        self.c = TestClient(app)
        rid = db.start_run("test")
        now = api._now_iso()
        self.ids = {}
        for name, st, kw in [("Acme", "handed_to_human", {"owner": "human"}),
                             ("Bolt", "booked", {"urgent": True, "book": {"start": now}}),
                             ("Cyan", "closed_no_response", {}),
                             ("Dune", "awaiting_reply", {"next_act": "follow_up", "next_at": now})]:
            dom = name.lower() + ".example"
            cid = db.save_company({"name": name, "domain": dom, "run_id": rid, "status": "qualified", "score": 80,
                                   "tier": "Hot", "icp_fit": 1,
                                   "evidence": {"compliance": {"value": "in_progress", "evidence": [{"text": "SOC 2 audit underway", "url": ""}]}}})
            db.save_contacts(cid, rid, [{"name": "Dana Lee", "title": "CISO", "tier": 1, "email": f"dana@{dom}", "is_primary": True}])
            with db.connect() as c:
                ctid = c.execute("SELECT id FROM contacts WHERE company_id=?", (cid,)).fetchone()[0]
                fid = "fl_" + name.upper()
                s = state(fid, cid, ctid, st, **kw)
                c.execute("INSERT INTO flow_state(flow_id, company_id, contact_id, rev, state_json, state_hash, active, created_at, updated_at) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (fid, cid, ctid, 2, json.dumps(s), "h", int(st != "closed_no_response"), T0, T0))
                c.execute("INSERT INTO threads(flow_id, company_id, contact_id, state, owner, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                          (fid, cid, ctid, st, kw.get("owner", "agent"), T0, T0))
                c.execute("INSERT INTO messages(flow_id, direction, kind, subject, body, at, created_at) VALUES (?,?,?,?,?,?,?)",
                          (fid, "out", "first_touch", "Hello", "First email body", T0, T0))
            self.ids[name] = (fid, cid)
        acme = self.ids["Acme"][0]
        with db.connect() as c:
            c.execute("INSERT INTO messages(flow_id, direction, kind, subject, body, body_clean, at, classified_intent, confidence, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)", (acme, "in", "inbound", "Re: Hello", "What does it cost?", "What does it cost?",
                                                       "2026-12-19T09:00:00Z", "question", 0.93, T0))
            self.draft_ok = c.execute("INSERT INTO flow_drafts(flow_id, kind, step_key, based_on_rev, subject, body, status, prompt_name, prompt_version, created_at) "
                                      "VALUES (?,?,?,?,?,?,?,?,?,?)", (acme, "conversation", f"{acme}:reply:1", 2, "Re: Hello", "Answer body", "review",
                                                                       "conversation", "1", T0)).lastrowid
            self.draft_bad = c.execute("INSERT INTO flow_drafts(flow_id, kind, step_key, based_on_rev, subject, body, status, hold_reason, created_at) "
                                       "VALUES (?,?,?,?,?,?,?,?,?)", (acme, "follow_up", f"{acme}:follow_up:1", 2, "Hi", "Bad body!", "held",
                                                                      "forbidden content", T0)).lastrowid
            c.execute("INSERT INTO validation_results(draft_id, check_name, passed, detail, created_at) VALUES (?,?,?,?,?)",
                      (self.draft_ok, "grounding", 1, "", T0))
            c.execute("INSERT INTO validation_results(draft_id, check_name, passed, detail, created_at) VALUES (?,?,?,?,?)",
                      (self.draft_bad, "forbidden", 0, "exclamation mark", T0))
            c.execute("INSERT INTO queue_items(flow_id, kind, reason, urgent, created_at) VALUES (?,?,?,?,?)", (acme, "handoff", "limit_reached", 0, T0))
            self.q_urgent = c.execute("INSERT INTO queue_items(flow_id, kind, reason, urgent, created_at) VALUES (?,?,?,?,?)",
                                      (None, "unmatched", "reply from unknown sender", 1, "2026-12-19T00:00:00Z")).lastrowid
            self.handoff = c.execute("INSERT INTO handoffs(flow_id, reason, summary_json, created_at) VALUES (?,?,?,?)",
                                     (acme, "limit_reached", json.dumps({"headline": "Pricing question", "why_qualified": ["SOC 2"]}), T0)).lastrowid
            c.execute("INSERT INTO bookings(flow_id, start_utc, end_utc, status, created_at) VALUES (?,?,?,?,?)",
                      (self.ids["Bolt"][0], now, now, "booked", T0))
            c.execute("INSERT INTO thread_events(flow_id, seq, at, event_type, from_state, to_state, actor, payload_json) VALUES (?,?,?,?,?,?,?,?)",
                      (acme, 1, T0, "sent", "drafted", "awaiting_reply", "system", "{}"))
            c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, model, output_json, final_action, created_at) VALUES (?,?,?,?,?,?,?)",
                      (acme, "classifier", "1", "m", json.dumps({"intent": "question", "confidence": 0.93, "summary": "asks price"}), "classified", T0))
            c.execute("INSERT INTO service_health(service, status, last_error, updated_at) VALUES (?,?,?,?)", ("gmail_send", "needs_reauth", "invalid_grant", T0))

    def tearDown(self):
        config.DB_PATH = self._db
        self.tmp.cleanup()

    def missing(self):
        def boom(name):
            raise ImportError(f"No module named 'leadengine.flow.{name}'")
        return mock.patch.object(api, "_load", side_effect=boom)

    def fakes(self, **mods):
        def load(name):
            if name in mods:
                return mods[name]
            raise ImportError(name)
        return mock.patch.object(api, "_load", side_effect=load)


class ReadTests(ApiBase):
    def test_inbox_and_filters(self):
        r = self.c.get("/api/flow/inbox").json()
        self.assertEqual(r["counts"], {"needs_me": 1, "waiting": 1, "booked": 1, "closed": 1})
        row = next(x for x in r["rows"] if x["company"] == "Acme")
        for k in ("flow_id", "state", "owner", "next_action_at", "last_message", "bucket", "drafts_waiting"):
            self.assertIn(k, row)
        self.assertEqual(row["last_message"]["dir"], "in")
        self.assertEqual([x["company"] for x in self.c.get("/api/flow/inbox?filter=booked").json()["rows"]], ["Bolt"])
        self.assertEqual(self.c.get("/api/flow/inbox?filter=nope").status_code, 400)

    def test_thread_view(self):
        t = self.c.get("/api/flow/" + self.ids["Acme"][0]).json()
        for k in ("messages", "classifier", "evidence", "next_action", "card", "raw", "events", "decisions", "why", "drafts", "handoff", "queue"):
            self.assertIn(k, t)
        self.assertEqual(len(t["messages"]), 2)
        self.assertEqual((t["classifier"]["intent"], t["classifier"]["confidence"]), ("question", 0.93))
        self.assertTrue(t["evidence"][0]["used"])
        facets = {f["facet"] for f in t["card"]}
        self.assertTrue({"who", "st", "n", "slots", "msgs", "obj"} <= facets)
        n = next(f for f in t["card"] if f["facet"] == "n")
        self.assertIn(["fu", "1/3"], n["cells"])
        self.assertEqual(t["raw"]["id"], self.ids["Acme"][0])
        self.assertEqual(t["events"][0]["event_type"], "sent")
        self.assertEqual(self.c.get("/api/flow/fl_NOPE").status_code, 404)

    def test_review_handoffs_queue(self):
        r = self.c.get("/api/flow/review").json()
        self.assertEqual(r["count"], 2)
        bad = next(x for x in r["rows"] if x["id"] == self.draft_bad)
        self.assertEqual(bad["checks_failed"], ["forbidden"])
        self.assertEqual(bad["company"], "Acme")
        h = self.c.get("/api/flow/handoffs").json()
        self.assertEqual(h["rows"][0]["summary"]["headline"], "Pricing question")
        q = self.c.get("/api/flow/queue").json()
        self.assertEqual(q["count"], 2)
        self.assertTrue(q["rows"][0]["urgent"])               # urgent first

    def test_health_and_today(self):
        h = self.c.get("/api/flow/health").json()
        gs = next(s for s in h["services"] if s["service"] == "gmail_send")
        self.assertTrue(gs["needs_reconnect"])
        self.assertEqual(gs["label"], "needs reconnect")
        self.assertEqual(h["global_pause"]["on"], False)
        self.assertEqual(set(h["autopilot"]), set(config_scopes()))
        self.assertFalse(any(h["autopilot"].values()))
        self.assertFalse(h["conversation_unlock"]["unlocked"])
        t = self.c.get("/api/flow/today").json()
        self.assertEqual(t["replies_waiting"], 1)
        self.assertEqual(t["drafts_waiting"], 2)
        self.assertEqual(t["followups_due_today"], 1)
        self.assertEqual(t["calls_this_week"], 1)
        self.assertTrue(any(u["flow_id"] == self.ids["Bolt"][0] and u["call_at"] for u in t["urgent"]))

    def test_crm_csv(self):
        from leadengine.flow.crm.sync import sync_flow
        self.assertTrue(sync_flow(self.ids["Bolt"][0]))
        r = self.c.get("/api/flow/crm.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["content-type"])
        self.assertIn("Bolt", r.text)
        self.assertIn("Call booked", r.text)


def config_scopes():
    from leadengine.flow import config as fcfg
    return fcfg.AUTOPILOT_SCOPES


class ActionTests(ApiBase):
    def test_actions_without_modules_give_503(self):
        acme = self.ids["Acme"][0]
        with self.missing():
            for path, body in [(f"/api/flow/{acme}/pause", {}), (f"/api/flow/{acme}/resume", {}),
                               (f"/api/flow/review/{self.draft_ok}/approve", {}),
                               (f"/api/flow/review/{self.draft_ok}/regenerate", {}),
                               (f"/api/flow/handoffs/{self.handoff}/resolve", {"resolution": "close"}),
                               ("/api/flow/global_pause", {"on": True}), ("/api/flow/health/gmail_send/reset_auth", {})]:
                r = self.c.post(path, json=body)
                self.assertEqual(r.status_code, 503, path)
                self.assertIn("not available", r.json()["detail"])
        with db.connect() as c:   # nothing changed on a 503
            self.assertIsNone(c.execute("SELECT resolved_at FROM handoffs WHERE id=?", (self.handoff,)).fetchone()[0])
            self.assertEqual(c.execute("SELECT status FROM flow_drafts WHERE id=?", (self.draft_ok,)).fetchone()[0], "review")

    def test_flow_action_with_flowstore(self):
        events = []
        fs = fake_module(step=lambda fid, ev: (events.append((fid, ev)) or ({"st": {"state": "paused"}}, [])))
        acme = self.ids["Acme"][0]
        with self.fakes(flowstore=fs):
            r = self.c.post(f"/api/flow/{acme}/pause", json={"note": "on holiday"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["state"], "paused")
            self.assertEqual(self.c.post(f"/api/flow/{acme}/park", json={}).status_code, 400)   # needs a date
            self.assertEqual(self.c.post(f"/api/flow/{acme}/explode", json={}).status_code, 404)
        fid, ev = events[0]
        self.assertEqual((fid, ev["type"], ev["actor"], ev["data"]["action"], ev["data"]["note"]),
                         (acme, "human", "human", "pause", "on holiday"))

    def test_engine_preferred_when_present(self):
        seen = []
        eng = fake_module(apply_human=lambda fid, ev: (seen.append(ev), ({"st": {"state": "conversing"}}, [{"do": "cancel_outbox"}]))[1])
        with self.fakes(engine=eng):
            r = self.c.post(f"/api/flow/{self.ids['Acme'][0]}/resume", json={}).json()
        self.assertTrue(r["effects_run"])
        self.assertEqual(seen[0]["data"]["action"], "resume")

    def test_review_edit_approve_discard(self):
        with self.missing():   # no validators: old results kept
            r = self.c.put(f"/api/flow/review/{self.draft_ok}", json={"subject": "Re: Hello", "body": "Answer body, edited by me"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["revalidated"])
        self.assertEqual(r.json()["edit_summary"]["words_added"], 4)
        with db.connect() as c:
            d = dict(c.execute("SELECT * FROM flow_drafts WHERE id=?", (self.draft_ok,)).fetchone())
            self.assertEqual((d["ai_body"], d["body"]), ("Answer body", "Answer body, edited by me"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM decisions WHERE final_action='human_edit'").fetchone()[0], 1)
        enq = []
        ob = fake_module(enqueue=lambda fid, key, kind, did, not_before=None: (enq.append(key), 7)[1])
        with self.fakes(outbox=ob):
            r = self.c.post(f"/api/flow/review/{self.draft_ok}/approve", json={})
            self.assertEqual(r.json()["status"], "queued")
            self.assertEqual(self.c.post(f"/api/flow/review/{self.draft_bad}/approve", json={}).status_code, 400)  # failed checks
            self.assertEqual(self.c.post(f"/api/flow/review/{self.draft_bad}/approve", json={"override": True}).status_code, 200)
        self.assertEqual(enq[0], f"{self.ids['Acme'][0]}:reply:1")
        r = self.c.post(f"/api/flow/review/{self.draft_ok}/discard")
        self.assertEqual(r.status_code, 400)                    # already queued
        self.assertEqual(self.c.get("/api/flow/review").json()["count"], 0)

    def test_edit_revalidates_when_validators_exist(self):
        st = fake_module(context_for=lambda s, purpose: {"purpose": purpose})
        vd = fake_module(validate=lambda d, ctx: [{"check": "forbidden", "passed": "!" not in d["body"], "detail": ""}])
        with self.fakes(state=st, validators=vd):
            r = self.c.put(f"/api/flow/review/{self.draft_bad}", json={"subject": "Hi", "body": "Calm body."})
        self.assertTrue(r.json()["revalidated"])
        self.assertEqual(r.json()["draft"]["checks_failed"], [])

    def test_regenerate_with_writers(self):
        st = fake_module(context_for=lambda s, purpose: {"purpose": purpose})
        wr = fake_module(write=lambda kind, ctx: {"subject": "New", "body": "New body", "claims_used": [], "model_json": {},
                                                   "prompt_name": "conversation", "prompt_version": "2"},
                         validate=lambda d, ctx: [{"check": "schema", "passed": True, "detail": ""}])
        with self.fakes(state=st, writers=wr):
            r = self.c.post(f"/api/flow/review/{self.draft_ok}/regenerate")
        self.assertEqual(r.status_code, 200, r.text)
        rows = self.c.get("/api/flow/review").json()["rows"]
        new = next(x for x in rows if x["id"] == r.json()["draft_id"])
        self.assertEqual((new["body"], new["status"], new["validation"][0]["check"]), ("New body", "review", "schema"))
        self.assertNotIn(self.draft_ok, [x["id"] for x in rows])

    def test_handoff_and_queue_resolve(self):
        fs = fake_module(step=lambda fid, ev: ({"st": {"state": "awaiting_reply"}}, []))
        with self.fakes(flowstore=fs):
            self.assertEqual(self.c.post(f"/api/flow/handoffs/{self.handoff}/resolve", json={"resolution": "park"}).status_code, 400)
            r = self.c.post(f"/api/flow/handoffs/{self.handoff}/resolve", json={"resolution": "park", "until": "2027-01-10"})
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.c.get("/api/flow/handoffs").json()["count"], 0)
        self.assertEqual(self.c.get("/api/flow/queue").json()["count"], 1)   # the handoff queue item closed too
        with self.missing():   # queue resolve works without flowstore (plain SQL fallback)
            self.assertEqual(self.c.post(f"/api/flow/queue/{self.q_urgent}/resolve", json={"resolution": "done"}).status_code, 200)
        self.assertEqual(self.c.get("/api/flow/queue").json()["count"], 0)

    def test_global_pause_reset_auth_and_scopes(self):
        calls = []
        wd = fake_module(set_global_pause=lambda on, reason=None: calls.append(("pause", on)))
        rs = fake_module(reset_auth=lambda s: calls.append(("reset", s)))
        with self.fakes(watchdog=wd, resilience=rs):
            self.assertEqual(self.c.post("/api/flow/global_pause", json={"on": True}).status_code, 200)
            self.assertEqual(self.c.post("/api/flow/health/gmail_send/reset_auth").status_code, 200)
            self.assertEqual(self.c.post("/api/flow/health/bogus/reset_auth").status_code, 400)
        self.assertEqual(calls, [("pause", True), ("reset", "gmail_send")])
        r = self.c.post("/api/flow/autopilot", json={"scope": "follow_ups", "on": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.c.get("/api/flow/health").json()["autopilot"]["follow_ups"])
        self.assertEqual(self.c.post("/api/flow/autopilot", json={"scope": "conversation_replies", "on": True}).status_code, 400)
        self.assertEqual(self.c.post("/api/flow/autopilot", json={"scope": "nope", "on": True}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
