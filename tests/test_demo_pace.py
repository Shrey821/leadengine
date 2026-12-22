"""Dummy dataset only: no 24 h thread gap (so a demo reply goes out on the next pass). Real data keeps it."""
import unittest

from leadengine.flow import config
from leadengine.flow import state as S


def _state(outs):
    return {"st": {"state": "handed_to_human", "owner": "human"}, "n": {},
            "msgs": {"cols": ["i", "dir", "at", "intent", "conf", "sum"],
                     "rows": [[i, "out", at, "reply", None, ""] for i, at in enumerate(outs)]}}


class DemoPaceTests(unittest.TestCase):
    def tearDown(self):
        config.DEMO_PACE = False

    def test_real_data_keeps_the_gap(self):
        config.DEMO_PACE = False
        self.assertEqual(config.gap_hours(), config.MIN_HOURS_BETWEEN_SENDS)
        errs = S.invariant_errors(_state(["2026-12-21T10:00:00Z", "2026-12-21T10:05:00Z"]))
        self.assertIn("two outbound messages inside the minimum gap", errs)

    def test_dummy_data_skips_the_gap(self):
        config.DEMO_PACE = True
        self.assertEqual(config.gap_hours(), 0)
        errs = S.invariant_errors(_state(["2026-12-21T10:00:00Z", "2026-12-21T10:05:00Z"]))
        self.assertNotIn("two outbound messages inside the minimum gap", errs)

    def test_answer_after_a_reply_is_not_a_gap_violation_on_real_data(self):
        config.DEMO_PACE = False
        s = _state(["2026-12-21T10:00:00Z", "2026-12-21T10:05:00Z"])
        s["msgs"]["rows"].insert(1, [9, "in", "2026-12-21T10:02:00Z", "question", 0.9, ""])
        self.assertNotIn("two outbound messages inside the minimum gap", S.invariant_errors(s))

    def test_answering(self):
        self.assertTrue(S.answering({"last_out": "2026-12-21T10:00:00Z", "last_in": "2026-12-21T10:02:00Z"}))
        self.assertFalse(S.answering({"last_out": "2026-12-21T10:03:00Z", "last_in": "2026-12-21T10:02:00Z"}))
        self.assertFalse(S.answering({"last_out": "2026-12-21T10:03:00Z", "last_in": None}))


if __name__ == "__main__":
    unittest.main()
