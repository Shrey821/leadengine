"""Definition of done item 1: every lifecycle scenario of `python -m leadengine flow demo` ends in the expected
state and CRM stage. Each scenario uses its own temp DB, a fake clock, inbox, calendar and sender, the local
CRM and a scripted model (no network, no tokens). Run: python -m unittest tests.test_flow_lifecycle -v"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from leadengine.flow import demo_flow


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, name):
        r = demo_flow.run_scenario(name, Path(self.tmp.name))
        self.assertTrue(r["ok"], f"{name}: {r['problems']}")
        self.assertEqual(r["state"], r["expected_state"])
        self.assertEqual(r["crm_stage"], r["expected_stage"])
        return r


class LifecycleScenarios(_Base):
    pass


def _make(name):
    def test(self):
        self.check(name)
    test.__name__ = f"test_{name}"
    return test


for _n in demo_flow.NAMES:
    setattr(LifecycleScenarios, f"test_{_n}", _make(_n))


class ScenarioDetails(_Base):
    """A few outcomes beyond the final state."""

    def test_silence_sends_three_follow_ups_and_a_closing_note(self):
        r = self.check("silence")
        self.assertEqual(r["sent"].count("follow_up"), 3)
        self.assertEqual(r["sent"][-1], "closing")

    def test_booked_sends_a_confirmation(self):
        r = self.check("booked")
        self.assertIn("confirmation", r["sent"])

    def test_unknown_scenario_is_refused(self):
        with self.assertRaises(ValueError):
            demo_flow.run("nope", log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
