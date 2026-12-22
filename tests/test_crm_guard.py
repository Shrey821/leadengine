"""The outside CRM (Zoho) is only used from the real and dummy databases; demo/tests/temp DBs stay local.
Records from the dummy dataset are labelled "[Demo]". No network."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from leadengine import config as core, dataset, db
from leadengine.flow import config
from leadengine.flow.crm import get_provider, remote_allowed
from leadengine.flow.crm.local import LocalCRM
from leadengine.flow.crm.zoho import ZohoCRM


class CRMGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db, self._demo = core.DB_PATH, core.DEMO
        core.DEMO = False

    def tearDown(self):
        core.DB_PATH, core.DEMO = self._db, self._demo
        self.tmp.cleanup()

    def test_temp_db_always_uses_the_local_crm(self):
        core.DB_PATH = Path(self.tmp.name) / "t.db"
        with mock.patch.object(config, "CRM_PROVIDER", "zoho"):
            self.assertFalse(remote_allowed())
            self.assertIsInstance(get_provider(), LocalCRM)

    def test_demo_mode_always_uses_the_local_crm(self):
        core.DB_PATH = dataset.DUMMY_DB
        core.DEMO = True
        with mock.patch.object(config, "CRM_PROVIDER", "zoho"):
            self.assertIsInstance(get_provider(), LocalCRM)

    def test_dummy_and_real_databases_may_use_zoho(self):
        with mock.patch.object(config, "CRM_PROVIDER", "zoho"):
            for path in (dataset.DUMMY_DB, dataset.REAL_DB):
                core.DB_PATH = path
                self.assertIsInstance(get_provider(), ZohoCRM)

    def test_dummy_records_are_labelled_demo(self):
        crm = ZohoCRM(client_id="x", client_secret="y", refresh_token="z")
        p = {"company": {"name": "Acme"}, "flow_id": "fl_1", "stage": "Emailed"}
        with mock.patch.object(dataset, "is_dummy", return_value=True):
            self.assertEqual(crm.account_record(p)["Account_Name"], "[Demo] Acme")
            self.assertTrue(crm.deal_record(p, {"company": "1"}, True)["Deal_Name"].startswith("[Demo] Acme"))
        with mock.patch.object(dataset, "is_dummy", return_value=False):
            self.assertEqual(crm.account_record(p)["Account_Name"], "Acme")


if __name__ == "__main__":
    unittest.main()
