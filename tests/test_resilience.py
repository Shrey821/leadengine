"""Resilience layer: outages must not burn tokens or cause retry storms. No real network: ai.ask_json and
httpx are mocked; time is a controllable fake."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

from leadengine import ai, config as core_config, db
from leadengine.flow import config, resilience as R

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = core_config.DB_PATH
        core_config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        self.t = T0
        p = mock.patch.object(R, "_now", lambda: self.t)
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.object(ai, "enabled", return_value=True)
        e.start()
        self.addCleanup(e.stop)
        self._saved = {k: getattr(config, k) for k in ("LLM_MAX_CALLS_PER_HOUR", "LLM_MAX_CALLS_PER_DAY",
                                                       "LLM_MAX_CALLS_PER_FLOW_PER_DAY", "BREAKER_FAILS_TO_OPEN",
                                                       "BREAKER_BASE_COOLDOWN_S", "BREAKER_MAX_COOLDOWN_S")}
        config.BREAKER_FAILS_TO_OPEN, config.BREAKER_BASE_COOLDOWN_S, config.BREAKER_MAX_COOLDOWN_S = 2, 60, 1800

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)
        core_config.DB_PATH = self._db
        self.tmp.cleanup()

    def advance(self, **kw):
        self.t = self.t + timedelta(**kw)


def connect_error(*_a, **_k):
    raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")


class TestClassify(Base):
    def test_kinds(self):
        self.assertEqual(R.classify_error(httpx.ConnectError("x")), "network")
        self.assertEqual(R.classify_error(httpx.ReadTimeout("x")), "network")
        self.assertEqual(R.classify_error(401), "auth")
        self.assertEqual(R.classify_error(403), "auth")
        self.assertEqual(R.classify_error(429), "quota")
        self.assertEqual(R.classify_error(503), "server")
        self.assertEqual(R.classify_error(400), "client")
        self.assertEqual(R.classify_error(404), "client")
        self.assertEqual(R.classify_error(RuntimeError("Gmail authorization expired or was revoked: run gmail-auth")), "auth")
        self.assertEqual(R.classify_error("HTTP 429: slow down"), "quota")
        self.assertEqual(R.classify_error("[WinError 10061] No connection could be made"), "network")
        self.assertEqual(R.classify_error(KeyError("x")), "client")


class TestNetworkOffline(Base):
    def test_network_down_n_steps_make_one_probe(self):
        fn = mock.Mock(side_effect=connect_error)
        with self.assertRaises(R.ServiceUnavailable):
            R.call("gmail_read", fn)
        self.assertEqual(fn.call_count, 1)
        # Every network service is now paused: 20 steps across services make zero calls.
        for svc in ("gmail_read", "gmail_send", "calendar", "crm", "hunter") * 4:
            with self.assertRaises(R.ServiceUnavailable) as cm:
                R.call(svc, fn)
            self.assertEqual(cm.exception.status, "offline")
        self.assertEqual(fn.call_count, 1)
        self.assertFalse(R.available("calendar")[0])
        # After the cooldown, N steps make exactly ONE probe call, not N.
        self.advance(seconds=61)
        for _ in range(10):
            with self.assertRaises(R.ServiceUnavailable):
                R.call("gmail_read", fn)
        self.assertEqual(fn.call_count, 2)

    def test_llm_blocked_when_offline_no_network_call(self):
        with self.assertRaises(R.ServiceUnavailable):
            R.call("gmail_read", connect_error)
        with mock.patch.object(ai, "ask_json") as ask:
            for i in range(5):
                self.assertIsNone(R.llm_json("classifier", "1", f"prompt {i}", flow_id="fl_1"))
            ask.assert_not_called()
        with db.connect() as c:
            n = c.execute("SELECT COUNT(*) FROM llm_calls WHERE outcome='breaker_blocked'").fetchone()[0]
        self.assertEqual(n, 5)

    def test_probe_success_closes_everything(self):
        with self.assertRaises(R.ServiceUnavailable):
            R.call("crm", connect_error)
        self.advance(seconds=61)
        self.assertEqual(R.call("crm", lambda: "ok"), "ok")
        self.assertTrue(R.available("gmail_send")[0])
        self.assertEqual(R.call("gmail_send", lambda: 1), 1)

    def test_cooldown_doubles_and_is_capped(self):
        fn = mock.Mock(side_effect=connect_error)
        with self.assertRaises(R.ServiceUnavailable):
            R.call("llm", fn)
        seen = [R._row(R.NETWORK)["cooldown_s"]]
        for _ in range(8):
            self.advance(seconds=seen[-1] + 1)
            with self.assertRaises(R.ServiceUnavailable):
                R.call("llm", fn)
            seen.append(R._row(R.NETWORK)["cooldown_s"])
        self.assertEqual(seen[:6], [60, 120, 240, 480, 960, 1800])
        self.assertTrue(all(s == 1800 for s in seen[5:]))
        self.assertEqual(fn.call_count, 9)       # one per cooldown, never more

    def test_probe_due_single_caller(self):
        with self.assertRaises(R.ServiceUnavailable):
            R.call("hunter", connect_error)
        self.assertFalse(R.probe_due("hunter"))
        self.advance(seconds=61)
        self.assertTrue(R.probe_due("hunter"))
        self.assertFalse(R.probe_due("hunter"))
        self.assertFalse(R.probe_due("calendar"))


class TestAuthQuotaServer(Base):
    def test_auth_failure_then_zero_calls(self):
        fn = mock.Mock(side_effect=R.ProviderHTTPError(401, "invalid_grant"))
        with self.assertRaises(R.ServiceUnavailable) as cm:
            R.call("gmail_send", fn)
        self.assertEqual(cm.exception.status, "needs_reauth")
        self.advance(days=3)                       # no cooldown ever unblocks auth
        for svc in ("gmail_send", "gmail_read", "calendar") * 5:
            with self.assertRaises(R.ServiceUnavailable):
                R.call(svc, fn)
        self.assertEqual(fn.call_count, 1)
        self.assertTrue(R.available("llm")[0])     # other services are unaffected
        R.reset_auth("gmail_send")
        ok = mock.Mock(return_value="sent")
        self.assertEqual(R.call("gmail_read", ok), "sent")

    def test_llm_auth_error_stops_llm_calls(self):
        def failing(prompt, log=print, retries=2, **kw):
            log("    LLM failed: HTTP 401: invalid api key")
            return None
        with mock.patch.object(ai, "ask_json", side_effect=failing) as ask:
            for i in range(6):
                self.assertIsNone(R.llm_json("classifier", "1", f"p{i}"))
            self.assertEqual(ask.call_count, 1)
        self.assertEqual(R._row("llm")["status"], "needs_reauth")

    def test_token_file_change_auto_resets(self):
        from leadengine.outreach import settings
        tok = Path(self.tmp.name) / "gmail_token.json"
        tok.write_text("{}")
        with mock.patch.object(settings, "GMAIL_TOKEN_FILE", tok):
            with self.assertRaises(R.ServiceUnavailable):
                R.call("gmail_read", mock.Mock(side_effect=RuntimeError("Gmail authorization expired or was revoked")))
            self.assertFalse(R.available("gmail_read")[0])
            st = tok.stat()
            os.utime(tok, (st.st_atime, st.st_mtime + 30))   # the user re-ran gmail-auth
            self.assertTrue(R.available("gmail_read")[0])
            self.assertEqual(R.call("gmail_read", lambda: "ok"), "ok")

    def test_429_honours_retry_after(self):
        resp = httpx.Response(429, headers={"Retry-After": "300"}, request=httpx.Request("GET", "https://x"))
        fn = mock.Mock(return_value=resp)
        with self.assertRaises(R.ServiceUnavailable) as cm:
            R.call("hunter", fn)
        self.assertEqual(cm.exception.status, "quota")
        self.advance(seconds=200)
        with self.assertRaises(R.ServiceUnavailable):
            R.call("hunter", fn)
        self.assertEqual(fn.call_count, 1)
        self.advance(seconds=101)
        fn.return_value = httpx.Response(200, request=httpx.Request("GET", "https://x"))
        R.call("hunter", fn)
        self.assertEqual(fn.call_count, 2)
        self.assertEqual(R._row("hunter")["status"], "ok")

    def test_server_errors_open_after_threshold(self):
        fn = mock.Mock(side_effect=R.ProviderHTTPError(503))
        for _ in range(2):
            with self.assertRaises(R.ServiceUnavailable):
                R.call("crm", fn)
        for _ in range(5):
            with self.assertRaises(R.ServiceUnavailable):
                R.call("crm", fn)
        self.assertEqual(fn.call_count, 2)
        self.assertTrue(R.available("gmail_send")[0])   # a CRM outage doesn't pause email

    def test_client_4xx_does_not_trip_breaker(self):
        fn = mock.Mock(side_effect=R.ProviderHTTPError(400, "bad field"))
        for _ in range(6):
            with self.assertRaises(R.ProviderHTTPError):
                R.call("crm", fn)
        self.assertEqual(fn.call_count, 6)
        self.assertTrue(R.available("crm")[0])
        self.assertEqual(R._row("crm")["status"], "ok")

    def test_health_lists_services(self):
        with self.assertRaises(R.ServiceUnavailable):
            R.call("gmail_read", connect_error)
        h = {x["service"]: x for x in R.health()}
        self.assertEqual(set(h), set(R.SERVICES) | {"network"})
        self.assertFalse(h["network"]["available"])
        self.assertFalse(h["calendar"]["available"])
        self.assertIn("cap_hour", h["llm"])
        self.assertNotIn("token_mtime", str(h))


class TestLLM(Base):
    def test_calls_with_zero_retries_and_caches(self):
        with mock.patch.object(ai, "ask_json", return_value={"intent": "question"}) as ask:
            a = R.llm_json("classifier", "1", "same prompt", flow_id="fl_1")
            b = R.llm_json("classifier", "1", "same prompt", flow_id="fl_1")
        self.assertEqual(a, b)
        self.assertEqual(ask.call_count, 1)        # cache hit: zero calls
        self.assertEqual(ask.call_args.kwargs["retries"], 0)
        with db.connect() as c:
            d = c.execute("SELECT * FROM decisions ORDER BY id").fetchall()
        self.assertEqual([r["cached"] for r in d], [0, 1])
        self.assertEqual(d[0]["prompt_version"], "1")
        # a new prompt version is a cache miss
        with mock.patch.object(ai, "ask_json", return_value={"intent": "question"}) as ask:
            R.llm_json("classifier", "2", "same prompt")
        self.assertEqual(ask.call_count, 1)

    def test_cache_expires(self):
        with mock.patch.object(ai, "ask_json", return_value={"x": 1}) as ask:
            R.llm_json("p", "1", "q")
            self.advance(days=config.LLM_CACHE_DAYS + 1)
            R.llm_json("p", "1", "q")
        self.assertEqual(ask.call_count, 2)

    def test_budget_blocks(self):
        config.LLM_MAX_CALLS_PER_FLOW_PER_DAY = 3
        with mock.patch.object(ai, "ask_json", return_value={"x": 1}) as ask:
            out = [R.llm_json("p", "1", f"q{i}", flow_id="fl_a") for i in range(5)]
            self.assertEqual(ask.call_count, 3)
            self.assertEqual(out[3:], [None, None])
            self.assertIsNotNone(R.llm_json("p", "1", "other", flow_id="fl_b"))   # other flows still run
            config.LLM_MAX_CALLS_PER_HOUR = 4
            self.assertIsNone(R.llm_json("p", "1", "hourly", flow_id="fl_c"))
            self.advance(hours=2)
            self.assertIsNotNone(R.llm_json("p", "1", "later", flow_id="fl_c"))
            config.LLM_MAX_CALLS_PER_DAY = 5
            self.assertIsNone(R.llm_json("p", "1", "daily", flow_id="fl_d"))
        with db.connect() as c:
            self.assertGreaterEqual(c.execute("SELECT COUNT(*) FROM llm_calls WHERE outcome='budget_blocked'").fetchone()[0], 3)

    def test_schema_repair_at_most_once(self):
        check = lambda r: None if r.get("intent") == "question" else "intent missing"   # noqa: E731
        with mock.patch.object(ai, "ask_json", return_value={"bad": True}) as ask:
            self.assertIsNone(R.llm_json("p", "1", "q", schema_check=check))
        self.assertEqual(ask.call_count, 2)
        self.assertIn("rejected: intent missing", ask.call_args_list[1].args[0])
        with mock.patch.object(ai, "ask_json", side_effect=[{"bad": 1}, {"intent": "question"}]) as ask:
            self.assertEqual(R.llm_json("p", "1", "q2", schema_check=check), {"intent": "question"})
        self.assertEqual(ask.call_count, 2)
        with db.connect() as c:
            acts = [r[0] for r in c.execute("SELECT final_action FROM decisions ORDER BY id")]
        self.assertEqual(acts, ["invalid_after_repair", "ok"])

    def test_bad_json_gets_one_repair_and_no_breaker(self):
        def bad(prompt, log=print, retries=2, **kw):
            log("    LLM failed: Expecting value: line 1 column 1 (char 0)")
            return None
        with mock.patch.object(ai, "ask_json", side_effect=bad) as ask:
            self.assertIsNone(R.llm_json("p", "1", "q"))
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(R._row("llm")["status"], "ok")

    def test_llm_network_failure_opens_offline_state(self):
        def down(prompt, log=print, retries=2, **kw):
            log("    LLM failed: [Errno 11001] getaddrinfo failed")
            return None
        with mock.patch.object(ai, "ask_json", side_effect=down) as ask:
            for i in range(10):
                self.assertIsNone(R.llm_json("p", "1", f"q{i}"))
            self.assertEqual(ask.call_count, 1)
            self.advance(seconds=61)
            for i in range(10):
                R.llm_json("p", "1", f"r{i}")
            self.assertEqual(ask.call_count, 2)    # one probe after the cooldown
        self.assertFalse(R.available("gmail_send")[0])

    def test_disabled_llm_makes_no_call(self):
        with mock.patch.object(ai, "enabled", return_value=False), mock.patch.object(ai, "ask_json") as ask:
            self.assertIsNone(R.llm_json("p", "1", "q"))
        ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
