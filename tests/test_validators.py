"""Validator tests (section 10.2, Definition of done item 8). Offline: no model, no network.
Run: python -m unittest tests.test_validators -v"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from leadengine import config, db
from leadengine.flow import validators, writers

COMPANY = {"id": 1, "name": "Acme", "domain": "acme.example", "website": "https://acme.example/",
           "headline": "Acme raises $20M Series A", "source_url": "https://techcrunch.com/x",
           "one_liner": "Payments software for finance teams",
           "evidence": {"compliance_hiring": {"value": True, "roles": ["Compliance Manager"],
                                              "evidence": [{"text": "Open roles: Compliance Manager (SOC 2)",
                                                            "url": "https://acme.example/careers"}]},
                        "compliance": {"value": "in_progress", "frameworks": ["SOC 2"],
                                       "evidence": [{"text": "Our SOC 2 Type II audit is underway",
                                                     "url": "https://acme.example/security"}]}}}
CONTACT = {"id": 7, "name": "Dana Lee", "title": "Head of Compliance", "email": "dana@acme.example"}
GOOD_BODY = ("I saw Acme is hiring a Compliance Manager for SOC 2 work. Sprinto automates evidence collection "
             "across 300+ integrations. Would a 20-minute call to compare notes help?")


def make_ctx(**extra) -> dict:
    ctx = writers.base_ctx(COMPANY, CONTACT, flow_id="fl_TEST", thread_subject="Acme + SOC 2",
                           flow_state={"who": {"known_senders": ["dana@acme.example"]}},
                           other_flow_names=["Bolt", "Priya Nair"], calendar_titles=["Board prep with Sequoia"],
                           calendar_attendees=[{"email": "ravi@other.example", "name": "Ravi Kumar"}],
                           style_examples=[])
    ctx.update(extra)
    return ctx


def make_draft(body=GOOD_BODY, **over) -> dict:
    d = {"kind": "follow_up", "n": 1, "subject": "Re: Acme + SOC 2", "body": body,
         "claims_used": ["compliance_hiring#roles"], "cta": "call", "next_action": None, "needs_human": False,
         "risk_flags": [], "model_json": {}, "prompt_name": "follow_up", "prompt_version": "1.0", "fallback": True,
         "to": "dana@acme.example", "blocks": {}}
    d.update(over)
    return d


def failed(results) -> dict:
    return {r["check"]: r["detail"] for r in results if not r["passed"]}


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.ctx = make_ctx()

    def assertBlocked(self, draft, check, ctx=None):
        bad = failed(validators.validate(draft, ctx or self.ctx))
        self.assertIn(check, bad, f"expected {check} to fail; failures: {bad}")
        return bad

    def test_good_draft_passes(self):
        res = validators.validate(make_draft(), self.ctx)
        self.assertEqual(failed(res), {})
        self.assertTrue(validators.passed(res))
        names = {r["check"] for r in res}
        for c in ("schema", "grounding", "claims", "forbidden", "links", "structure", "recipient", "thread_lock",
                  "language", "tone", "times", "isolation", "calendar_privacy"):
            self.assertIn(c, names)

    def test_invented_number_blocked(self):
        bad = self.assertBlocked(make_draft(GOOD_BODY.replace("300+", "750+")), "grounding")
        self.assertIn("750", bad["grounding"])

    def test_invented_percentage_blocked(self):
        self.assertBlocked(make_draft(GOOD_BODY.replace("Sprinto automates", "Sprinto cuts 95% of")), "grounding")

    def test_invented_customer_blocked(self):
        body = GOOD_BODY.replace("Sprinto automates", "Teams like Stripe and Notion use Sprinto, which automates")
        bad = self.assertBlocked(make_draft(body), "grounding")
        self.assertIn("Stripe", bad["grounding"])

    def test_invented_url_blocked(self):
        body = GOOD_BODY + " More at https://sprinto.com/case-studies/acme-story"
        self.assertBlocked(make_draft(body), "grounding")

    def test_invented_certification_blocked(self):
        body = GOOD_BODY.replace("SOC 2 work", "SOC 2 and FedRAMP work")
        bad = self.assertBlocked(make_draft(body), "grounding")
        self.assertIn("FedRAMP", bad["grounding"])

    def test_invented_time_blocked(self):
        body = GOOD_BODY.replace("Would a 20-minute call", "Would a call on Thursday at 3pm")
        self.assertBlocked(make_draft(body), "times")

    def test_time_from_offered_slots_allowed(self):
        ctx = make_ctx(offered_slots="1. Thursday 7 January, 6:30 pm IST (8:00 am EST)")
        d = make_draft("Thursday works on my side as well.\n\n{{SLOTS}}\n\nReply with the number that works for you.",
                       kind="slot_nudge", claims_used=[], cta="call")
        self.assertNotIn("times", failed(validators.validate(d, ctx)))

    def test_slot_dicts_checked_against_rendered_set(self):
        slots = [{"n": 1, "start": "2027-01-07T13:00:00Z", "end": "2027-01-07T13:20:00Z"},
                 {"n": 2, "start": "2027-01-08T05:30:00Z", "end": "2027-01-08T05:50:00Z"}]
        ctx = make_ctx(offered_slots=slots, lead_tz="America/New_York", lead_timezone_known=True)
        good = make_draft("Thanks for agreeing to talk. The call is 20 minutes.\n\n{{SLOTS}}\n\n"
                          "Reply with the number that works for you.", kind="slot_offer", claims_used=[])
        self.assertNotIn("times", failed(validators.validate(good, ctx)))
        bad = make_draft(good["body"].replace("The call", "I am also free at 4:15 pm. The call"))
        bad.update(kind="slot_offer", claims_used=[])
        self.assertIn("times", failed(validators.validate(bad, ctx)))

    def test_two_asks_blocked(self):
        body = GOOD_BODY + " Could you also send over your vendor list?"
        self.assertBlocked(make_draft(body), "structure")

    def test_three_question_marks_blocked(self):
        body = "Is audit prep on? Is SOC 2 a priority? Would a 20-minute call help?"
        bad = self.assertBlocked(make_draft(body, claims_used=[]), "structure")
        self.assertIn("question marks", bad["structure"])

    def test_link_not_on_allowlist_blocked(self):
        ctx = make_ctx(product_facts=writers.product_facts() + "\nSee https://evil.example/offer")
        body = GOOD_BODY + " Details: https://evil.example/offer"
        bad = self.assertBlocked(make_draft(body), "links", ctx)
        self.assertIn("evil.example", bad["links"])

    def test_allowlisted_link_passes_links_check(self):
        body = GOOD_BODY.replace("help?", "help? https://sprinto.com/get-a-demo/")
        self.assertNotIn("links", failed(validators.validate(make_draft(body), self.ctx)))

    def test_other_lead_name_blocked(self):
        body = GOOD_BODY.replace("I saw Acme", "Like Bolt, I saw Acme")
        bad = self.assertBlocked(make_draft(body), "isolation")
        self.assertIn("Bolt", bad["isolation"])

    def test_calendar_title_blocked(self):
        body = "Sorry, I have Board prep with Sequoia right after.\n\n{{SLOTS}}\n\nReply with the number that suits you."
        d = make_draft(body, kind="booked_change", outcome="countered", claims_used=[], cta="none")
        self.assertBlocked(d, "calendar_privacy")

    def test_calendar_attendee_blocked(self):
        body = GOOD_BODY.replace("I saw", "Ravi Kumar mentioned and I saw")
        self.assertBlocked(make_draft(body), "calendar_privacy")

    def test_forbidden_phrases_blocked(self):
        for phrase in ("I hope this finds you well. ", "Just bumping this. ", "We guarantee you will pass. ",
                       "Act now, this is urgent. "):
            with self.subTest(phrase=phrase):
                self.assertBlocked(make_draft(phrase + GOOD_BODY), "forbidden")

    def test_exclamation_emoji_and_price_blocked(self):
        self.assertBlocked(make_draft(GOOD_BODY + " Great news!"), "forbidden")
        self.assertBlocked(make_draft(GOOD_BODY + " \U0001F680"), "forbidden")
        self.assertBlocked(make_draft(GOOD_BODY.replace("Sprinto automates", "For $20 a month Sprinto automates")),
                           "forbidden")

    def test_all_caps_blocked(self):
        self.assertBlocked(make_draft(GOOD_BODY.replace("compare notes", "compare notes, REALLY")), "tone")

    def test_other_language_blocked(self):
        ctx = make_ctx(latest_reply="Hola, gracias por escribir. ¿Qué es exactamente lo que hace su empresa?")
        self.assertBlocked(make_draft(GOOD_BODY, kind="conversation", next_action="wait_for_reply"), "language", ctx)

    def test_unknown_claim_id_blocked(self):
        self.assertBlocked(make_draft(claims_used=["funding#9"]), "claims")

    def test_claim_of_other_company_blocked(self):
        ctx = make_ctx()
        ctx["evidence"]["stolen#0"] = {"id": "stolen#0", "kind": "prospect", "text": "x", "company_id": 99}
        self.assertBlocked(make_draft(claims_used=["compliance_hiring#roles", "stolen#0"]), "claims", ctx)

    def test_company_statement_needs_evidence_id(self):
        self.assertBlocked(make_draft(claims_used=[]), "claims")

    def test_word_limit_and_schema(self):
        self.assertBlocked(make_draft(" ".join(["word"] * 120) + " Would a 20-minute call help?"), "schema")
        self.assertBlocked(make_draft(cta="maybe"), "schema")
        bad = make_draft()
        del bad["claims_used"]
        self.assertBlocked(bad, "schema")

    def test_slot_token_rule(self):
        d = make_draft("Reply with the number that works for you.", kind="slot_offer", claims_used=[])
        bad = self.assertBlocked(d, "schema")
        self.assertIn("{{SLOTS}}", bad["schema"])
        d2 = make_draft("{{SLOTS}} and {{SLOTS}}. Reply with the number that works.", kind="slot_nudge",
                        claims_used=[])
        self.assertBlocked(d2, "schema")

    def test_model_wrote_greeting_or_signature_blocked(self):
        self.assertBlocked(make_draft("Hi Dana,\n\n" + GOOD_BODY), "structure")
        self.assertBlocked(make_draft(GOOD_BODY + "\n\nBest,\nShreyansh"), "structure")

    def test_recipient_and_thread_lock(self):
        fs = {"who": {"known_senders": ["dana@acme.example"]}}
        self.assertTrue(validators.check_recipient("Dana@Acme.example", fs)["passed"])
        self.assertFalse(validators.check_recipient("ceo@acme.example", fs)["passed"])
        self.assertFalse(validators.check_recipient("dana@acme.example, x@y.com", fs)["passed"])
        self.assertFalse(validators.check_recipient(["a@acme.example", "b@acme.example"], fs)["passed"])
        self.assertFalse(validators.check_recipient("dana@acme.example", {})["passed"])
        self.assertBlocked(make_draft(to="someone@else.example"), "recipient")
        self.assertBlocked(make_draft(cc="boss@acme.example"), "recipient")
        self.assertBlocked(make_draft(subject="Totally new subject"), "thread_lock")


class StoreAndVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        self.ctx = make_ctx()

    def tearDown(self):
        config.DB_PATH = self._db
        self.tmp.cleanup()

    def rows(self, draft_id):
        with db.connect() as c:
            return c.execute("SELECT check_name, passed FROM validation_results WHERE draft_id=?", (draft_id,)).fetchall()

    def test_results_stored_when_draft_has_id(self):
        res = validators.validate(make_draft(id=42), self.ctx)
        rows = self.rows(42)
        self.assertEqual(len(rows), len(res))
        self.assertTrue(all(r["passed"] for r in rows))
        validators.validate(make_draft(), self.ctx)          # no id: nothing stored
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM validation_results").fetchone()[0], len(res))

    def test_verifier_unavailable_blocks(self):
        with mock.patch.object(validators, "_llm", return_value=None):
            res = validators.verify(make_draft(id=5), self.ctx)
        self.assertEqual(len(res), 1)
        self.assertFalse(res[0]["passed"])
        self.assertIn("verifier unavailable", res[0]["detail"])
        self.assertEqual(len(self.rows(5)), 1)

    def test_verifier_false_blocks_and_true_passes(self):
        ok = {k: True for k in validators.VERIFIER_KEYS} | {"reasons": []}
        with mock.patch.object(validators, "_llm", return_value=ok) as m:
            res = validators.verify(make_draft(), self.ctx)
        self.assertTrue(validators.passed(res))
        self.assertEqual(m.call_args.kwargs["temperature"], 0.0)
        self.assertIn("<draft>", m.call_args.args[2])
        bad = ok | {"no_unsupported_claims": False, "reasons": ["invented customer"]}
        with mock.patch.object(validators, "_llm", return_value=bad):
            res = validators.verify(make_draft(), self.ctx)
        self.assertFalse(validators.passed(res))
        self.assertIn("invented customer", validators.hold_reason(res))

    def test_verifier_cannot_override_failed_code_check(self):
        code = validators.validate(make_draft(GOOD_BODY + " It is used by Stripe."), self.ctx)
        self.assertFalse(validators.passed(code))
        with mock.patch.object(validators, "_llm") as m:
            res = validators.verify(make_draft(), self.ctx, code_results=code)
        m.assert_not_called()                                   # no tokens spent on a held draft
        self.assertFalse(validators.passed(res))

    def test_verifier_uses_verifier_model(self):
        ok = {k: True for k in validators.VERIFIER_KEYS} | {"reasons": []}
        with mock.patch.object(validators.config, "VERIFIER_MODEL", "checker-model"), \
                mock.patch.object(validators, "_llm", return_value=ok) as m:
            validators.verify(make_draft(), self.ctx)
        self.assertEqual(m.call_args.kwargs["model"], "checker-model")


if __name__ == "__main__":
    unittest.main()
