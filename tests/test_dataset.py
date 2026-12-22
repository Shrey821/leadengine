"""Real and dummy data stay apart: no live runs and no real sends on the dummy dataset."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from leadengine import config, dataset, db, pipeline
from leadengine.outreach import settings, store
from leadengine.outreach.senders import DryRunSender, get_sender, provider_name


class TestDataset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (config.DEMO, config.DB_PATH, settings.EMAIL_PROVIDER, settings.DEMO_REDIRECT_TO)
        config.DEMO = False
        config.DB_PATH = Path(self.tmp.name) / "d.db"
        db.init()

    def tearDown(self):
        config.DEMO, config.DB_PATH, settings.EMAIL_PROVIDER, settings.DEMO_REDIRECT_TO = self.saved
        self.tmp.cleanup()

    def test_new_database_is_real(self):
        self.assertFalse(dataset.is_dummy())
        self.assertEqual(dataset.name(), "real")

    def test_no_live_run_on_dummy(self):
        dataset.mark_dummy()
        self.assertIsNone(pipeline.run_daily(trigger="manual"))
        self.assertEqual(db.list_runs(), [])            # not even a run record
        from leadengine.web import create_app
        r = TestClient(create_app(with_scheduler=False)).post("/api/runs")
        self.assertEqual(r.status_code, 400)
        self.assertIn("dummy", r.json()["detail"])

    def test_dummy_never_sends_for_real(self):
        settings.EMAIL_PROVIDER, settings.DEMO_REDIRECT_TO = "gmail", ""
        dataset.mark_dummy()
        self.assertEqual(provider_name(), "dryrun")
        self.assertIsInstance(get_sender(), DryRunSender)

    def test_dummy_sends_only_through_the_redirect(self):
        settings.EMAIL_PROVIDER, settings.DEMO_REDIRECT_TO = "gmail", "me@example.org"
        dataset.mark_dummy()
        self.assertEqual(provider_name(), "gmail")   # and guardrails deliver every email to me@example.org

    def test_real_database_cannot_be_marked_dummy(self):
        config.DB_PATH = dataset.REAL_DB
        with self.assertRaises(dataset.DummyDataError):
            dataset.mark_dummy()

    def test_snapshot_goes_only_into_dummy(self):
        snap = Path(self.tmp.name) / "snap.json"
        snap.write_text(json.dumps({t: [] for t in dataset.TABLES}), encoding="utf-8")
        with self.assertRaises(dataset.DummyDataError):
            dataset.import_snapshot(snap)
        dataset.mark_dummy()
        self.assertEqual(dataset.import_snapshot(snap)["companies"], 0)
        self.assertEqual(store.get_setting("dataset"), "dummy")


if __name__ == "__main__":
    unittest.main()
