"""Urgent email alerts: batched, sent once, capped per hour, no attempts while Gmail is paused.
Temp DB, fake sender, no network. Run: python -m unittest tests.test_alerts -v"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from leadengine import config as core_config
from leadengine import db
from leadengine.flow import alerts, clock, config, flowstore, resilience


class Recorder:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def send(self, to, subject, body, reply_to=None, headers=None):
        if self.fail:
            raise self.fail
        self.sent.append((to, subject, body))


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = core_config.DB_PATH
        core_config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        clock.set_fake(clock.parse("2026-12-22T05:00:00Z"))
        self._p = [mock.patch.object(config, "URGENT_NOTIFY", "dashboard,email"),
                   mock.patch.object(alerts, "ALERT_EMAIL", "me@example.com"),
                   mock.patch.object(resilience, "available", lambda s: (True, ""))]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        clock.set_fake(None)
        core_config.DB_PATH = self._db
        self.tmp.cleanup()

    def test_urgent_items_go_out_in_one_email_once(self):
        flowstore.add_queue_item("urgent", "lead wrote 5 minutes before the call", flow_id="fl_A", urgent=True)
        flowstore.add_queue_item("urgent", "unknown sender on a booked call", flow_id="fl_B", urgent=True)
        flowstore.add_queue_item("handoff", "not urgent", flow_id="fl_C")
        r = Recorder()
        self.assertEqual(alerts.send_due(r)["sent"], 2)
        self.assertEqual(len(r.sent), 1)                      # one email for both items
        to, subject, body = r.sent[0]
        self.assertEqual(to, "me@example.com")
        self.assertIn("2 urgent items", subject)
        self.assertNotIn("not urgent", body)
        self.assertEqual(alerts.send_due(r)["sent"], 0)       # never sent twice
        self.assertEqual(len(r.sent), 1)

    def test_disabled_when_dashboard_only(self):
        with mock.patch.object(config, "URGENT_NOTIFY", "dashboard"):
            flowstore.add_queue_item("urgent", "x", flow_id="fl_A", urgent=True)
            r = Recorder()
            self.assertEqual(alerts.send_due(r)["skipped"], "disabled")
            self.assertEqual(r.sent, [])

    def test_gmail_paused_makes_no_attempt(self):
        flowstore.add_queue_item("urgent", "x", flow_id="fl_A", urgent=True)
        r = Recorder()
        with mock.patch.object(resilience, "available", lambda s: (False, "offline")):
            res = alerts.send_due(r)
        self.assertEqual(r.sent, [])
        self.assertIn("paused", res["skipped"])
        p = json.loads(flowstore.open_queue_items()[0]["payload_json"])
        self.assertNotIn("alert_attempts", p)                  # waiting, not failing
        self.assertEqual(alerts.send_due(r)["sent"], 1)        # goes out once Gmail is back

    def test_errors_stop_after_max_attempts(self):
        flowstore.add_queue_item("urgent", "x", flow_id="fl_A", urgent=True)
        bad = Recorder(fail=RuntimeError("boom"))
        with mock.patch.object(resilience, "call", lambda svc, fn, *a, **k: fn(*a, **k)):
            for _ in range(alerts.ALERT_MAX_ATTEMPTS + 2):
                alerts.send_due(bad)
            self.assertEqual(alerts._pending(), [])           # given up: dashboard only

    def test_hourly_cap(self):
        r = Recorder()
        with mock.patch.object(alerts, "ALERT_MAX_PER_HOUR", 2):
            for i in range(4):
                flowstore.add_queue_item("urgent", f"item {i}", flow_id=f"fl_{i}", urgent=True)
                alerts.send_due(r)
                clock.set_fake(clock.now() + timedelta(minutes=5))
        self.assertEqual(len(r.sent), 2)


if __name__ == "__main__":
    unittest.main()
