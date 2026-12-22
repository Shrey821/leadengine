"""Disagreement score, hybrid retrieval and the learning simulation. Offline and deterministic."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from leadengine import ai, config, sim_learning
from leadengine.outreach import disagreement, retrieval, sending, settings, shadow, store

from tests.test_outreach import Base

DRAFT = """Subject: Acme and your audit

Hi Dana,

Hope your week is off to a great start!

I saw Acme is hiring a Compliance Manager.

We work with hundreds of fast-growing teams like yours.

Worth a 15-minute call next week?

Your Name"""


class TestDisagreement(unittest.TestCase):
    def test_unchanged_is_zero(self):
        d = disagreement.score(DRAFT, DRAFT, use_llm=False)
        self.assertEqual(d["score"], 0)
        self.assertEqual(d["severity"], "none")

    def test_counts_words_and_lines(self):
        m = disagreement.measure("Subject: s\n\na b c\nd e", "Subject: s\n\na b x\nd e")
        self.assertEqual((m["words_added"], m["words_removed"]), (1, 1))
        self.assertEqual((m["lines_added"], m["lines_removed"]), (1, 1))
        self.assertEqual(m["subject_changed"], 0)

    def test_severity_grows_with_the_edit(self):
        small = DRAFT.replace("I saw", "I noticed")
        big = "Subject: Quick question\n\nHey Dana,\n\nSaw the Compliance Manager role. Open to a chat?\n\nCheers,\nYour Name"
        s, b = disagreement.score(DRAFT, small, use_llm=False), disagreement.score(DRAFT, big, use_llm=False)
        self.assertLess(s["score"], 20)
        self.assertGreaterEqual(b["score"], 45)
        self.assertEqual(b["severity"], "high")

    def test_rule_judge_names_the_changes(self):
        after = DRAFT.replace("Hope your week is off to a great start!\n\n", "").replace(
            "We work with hundreds of fast-growing teams like yours.\n\n", "")
        j = disagreement.score(DRAFT, after, use_llm=False)
        self.assertIn("opener", j["categories"])
        self.assertIn("sprinto_pitch", j["categories"])
        self.assertEqual(j["judge"], "rules")

    def test_llm_judge_is_blended_and_falls_back(self):
        saved = ai.enabled, ai.ask_json
        try:
            ai.enabled = lambda: True
            ai.ask_json = lambda *a, **k: {"score": 90, "categories": ["tone"], "reasons": ["much more casual"]}
            after = DRAFT.replace("Hi Dana", "Hey Dana")
            d = disagreement.score(DRAFT, after, use_llm=True)
            self.assertEqual(d["judge"], "llm")
            self.assertTrue(d["structural"] < d["score"] < 90)
            ai.ask_json = lambda *a, **k: None   # LLM down: rules take over, structural score stands
            d = disagreement.score(DRAFT, after, use_llm=True)
            self.assertEqual(d["judge"], "rules")
            self.assertEqual(d["score"], d["structural"])
        finally:
            ai.enabled, ai.ask_json = saved

    def test_trend(self):
        t = disagreement.trend([{"score": s} for s in [60, 55, 50, 20, 10, 5]])
        self.assertEqual(t["direction"], "falling")


class TestRetrieval(unittest.TestCase):
    def p(self, stage, emp, areas, tier=1):
        return {"stage": stage, "stage_rank": retrieval.stage_rank(stage), "employees": emp,
                "size_band": retrieval.size_band(emp), "industries": areas, "frameworks": ["SOC 2"],
                "signals": ["compliance_hiring"], "lead_signal": "compliance_hiring", "poc_tier": tier}

    def test_metadata_prefers_the_same_segment(self):
        q = self.p("Series B", 120, ["Health data (PHI)"])
        same, _ = retrieval.metadata_score(q, self.p("Series B", 150, ["Health data (PHI)"]))
        other, _ = retrieval.metadata_score(q, self.p("Series A", 20, ["Financial services"]))
        self.assertGreater(same, other)

    def test_bm25(self):
        s = retrieval.bm25_scores("patient intake clinics", ["payroll software", "patient intake for clinics", ""])
        self.assertEqual(max(range(3), key=lambda i: s[i]), 1)
        self.assertEqual(s[0], 0)


class TestCaptureAndReadiness(Base):
    def test_send_is_captured_with_profile_and_disagreement(self):
        d = self.draft(self.cids[0])
        res = sending.send_draft(d["id"], mode="manual", learn="now", log=lambda *_: None)
        self.assertTrue(res["ok"], res)
        m = store.get_memory_by_send(res["send_id"])
        self.assertIsNotNone(m)
        self.assertEqual(m["score"], 0)                     # sent as drafted
        self.assertEqual(m["profile"]["stage"], "Series A")
        self.assertIn("finance", m["keywords"])

    def test_readiness_uses_disagreement(self):
        saved = settings.READY_MIN_SENT
        settings.READY_MIN_SENT = 1
        try:
            for i, cid in enumerate(self.cids):
                sid = store.add_send(draft_id=0, company_id=cid, provider="fake", to_email=f"x{i}@a.example",
                                     to_email_status="verified", ai_text="a", final_text="b", edit_ratio=0.5,
                                     send_mode="manual")
                store.save_memory(send_id=sid, company_id=cid, send_mode="manual", profile={}, keywords="",
                                  score=40, severity="medium")
                store.add_shadow(send_id=sid, company_id=cid, similarity=1, edit_ratio=0, passed_gate=1, disagreement=40)
            r = shadow.readiness()
            self.assertFalse(r["ready"])
            self.assertTrue(any("disagreement" in x for x in r["reasons"]))
            self.assertEqual(r["median_disagreement"], 40)
        finally:
            settings.READY_MIN_SENT = saved


class TestSimulation(unittest.TestCase):
    def test_hybrid_lowers_disagreement(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved = config.DB_PATH
            try:
                res = sim_learning.run(n=36, seed=3, log=lambda *_: None, write_report=False, db_dir=Path(tmp))
            finally:
                config.DB_PATH = saved
        self.assertLess(res["hybrid"]["last10"], res["hybrid"]["first10"])
        self.assertLess(res["hybrid"]["last10"], res["none"]["last10"])
        self.assertGreater(res["hybrid"]["precision"], res["simple"]["precision"])


if __name__ == "__main__":
    unittest.main()
