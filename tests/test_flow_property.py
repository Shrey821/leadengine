"""Property test of the loop (Definition of done item 6).

Thousands of seeded random event sequences run through the pure reducer with a simulated engine: replies of
every intent (low confidence, risk flags, stop words, auto mail), silence, duplicate webhooks, a crash in the
middle of a send (send_unknown, never resent), a slow provider, human actions and booked-call changes.
After every step and at the end we assert: no double send, no counter over its cap, no flow left without a
next action or a person, and every flow ends terminal, booked, or with a person.

A smaller part runs the same kind of sequences through the real flow store + outbox (SQLite)."""
from __future__ import annotations

import random
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from leadengine import config as core_config, db
from leadengine.flow import clock, config, flowstore, outbox, state as S

T0 = "2026-12-14T09:00:00Z"
SEQUENCES = 2000
SEED = 20261221
INTENTS = ["interested", "question", "slot_question", "objection", "not_interested", "wrong_person", "auto_reply",
           "unsubscribe", "unclear", "confirm_slot", "reschedule", "change_booked_call", "missed_call"]
DECISIONS = list(S.BOOKING_DECISIONS)
HUMAN = ["pause", "resume", "take_over", "close", "park", "mark_held", "mark_no_show", "add_sender"]


def plus(at, **kw):
    return clock.iso(clock.parse(at) + timedelta(**kw))


class Sim:
    """A tiny engine: executes effects the way the real engine must (outbox semantics included)."""

    def __init__(self, rng: random.Random, n: int):
        self.rng = rng
        tier = rng.choice(["hot", "warm", None])
        self.st = S.new_state(f"fl_P{n}", {"id": n, "name": "Co", "tier": tier, "score": rng.randint(30, 95)},
                              {"id": n, "name": "Lee", "email": "lee@co.example"}, tz=rng.choice(["UTC", "Asia/Kolkata",
                                                                                                    "America/New_York"]),
                              at=T0)
        self.now = T0
        self.outbox: dict[str, dict] = {}       # step_key -> {"kind","status","not_before"}
        self.sends: list[tuple[str, str, str]] = []
        self.msg = 0
        self.pending: list[dict] = []           # slots / calendar effects waiting for the engine
        self.inbound_log: list[dict] = []
        self.max_caps = {k: v[1] for k, v in self.st["n"].items()}
        self.apply({"type": "sent", "at": T0, "actor": "system",
                    "data": {"kind": "first_touch", "msg_id": "first"}})

    # -- core
    def apply(self, event):
        new, effects = S.apply(self.st, event)
        self.st = new
        for e in effects:
            if e["do"] == "write":
                if e["step_key"] not in self.outbox:              # UNIQUE(flow_id, step_key)
                    self.outbox[e["step_key"]] = {"kind": e["msg"], "status": "queued",
                                                  "not_before": e.get("not_before") or event["at"]}
            elif e["do"] == "cancel_outbox":
                for k in [k for k, r in self.outbox.items() if r["status"] == "queued"]:
                    del self.outbox[k]
            elif e["do"] in ("slots", "calendar"):
                self.pending.append(e)
        self.check()
        return effects

    def check(self):
        st = self.st
        for k, (used, cap) in st["n"].items():
            assert used <= cap, (k, used, cap)
            assert cap <= self.max_caps[k] + (1 if k == "rep" else 0) * 50, (k, cap)
        errs = S.invariant_errors(st)
        assert not errs, (errs, st["st"])
        assert S.size_bytes(st) <= config.FLOW_STATE_MAX_BYTES

    def ev(self, type_, actor="system", **data):
        return {"type": type_, "at": self.now, "actor": actor, "data": data}

    def tick(self, minutes):
        self.now = plus(self.now, minutes=minutes)

    # -- actions
    def inbound(self):
        r = self.rng
        if self.inbound_log and r.random() < 0.08:                # duplicate webhook
            return self.apply(dict(r.choice(self.inbound_log), at=self.now))
        self.msg += 1
        intent = r.choice(INTENTS)
        d = {"msg_id": f"in{self.msg}", "intent": intent, "confidence": r.choice([0.95, 0.9, 0.8, 0.5]),
             "summary": "s", "risk_flags": [], "sentiment": r.choice(["polite", "negative", "neutral"]),
             "extracted": {"objection_type": r.choice(["has_tool", "budget"])}}
        x = r.random()
        if x < 0.04:
            d["risk_flags"] = [r.choice(["hostile", "legal", "prompt_injection", "pricing", "competitor"])]
        elif x < 0.07:
            d["stop_rule"] = True
        elif x < 0.10:
            d["auto"] = True
        e = {"type": "inbound", "at": self.now, "actor": "system", "data": d}
        self.inbound_log.append(e)
        return self.apply(e)

    def timer(self):
        st = self.st["st"]
        if not st.get("next_at") or st["next_act"] == "none":
            return
        if st["next_at"] > self.now:
            self.now = st["next_at"]
        self.apply(self.ev("timer", kind=st["next_act"]))

    def deliver(self, crash_p=0.03, slow_p=0.03):
        """Send due queued rows once each. A crash leaves send_unknown (never resent)."""
        for key, row in list(self.outbox.items()):
            if row["status"] != "queued" or row["not_before"] > self.now:
                continue
            if self.st["st"]["state"] == "suppressed" or self.st["st"]["owner"] == "human":
                continue                                          # send-time checks (10.4)
            x = self.rng.random()
            if x < crash_p:
                row["status"] = "send_unknown"
                continue
            if x < crash_p + slow_p:                              # provider down: deferred, not counted
                row["not_before"] = plus(self.now, minutes=30)
                continue
            row["status"] = "sent"
            self.sends.append((key, row["kind"], self.now))
            e = self.ev("sent", kind=row["kind"], msg_id=f"out:{key}")
            self.apply(e)
            if self.rng.random() < 0.05:                          # duplicate provider webhook
                self.apply(e)

    def engine(self):
        while self.pending:
            e = self.pending.pop(0)
            if e["do"] == "slots":
                if self.rng.random() < 0.04:
                    self.apply(self.ev("handoff", reason="no valid slots"))
                    continue
                base = plus(self.now, days=3)
                slots = [{"n": i, "start": plus(base, hours=i), "end": plus(base, hours=i, minutes=20), "hold": f"h{i}"}
                         for i in (1, 2, 3)]
                self.apply(self.ev("slots_offered", slots=slots, purpose=e["purpose"], round=1))
            elif e["do"] == "calendar" and e["op"] in ("create_event", "patch_event") and e.get("start"):
                self.apply(self.ev("booked", ev="cal", start=e["start"], end=e["end"]))
        if self.st["st"]["state"] == "change_pending" and self.rng.random() < 0.8:
            ns = plus(self.now, minutes=15)
            self.apply(self.ev("booking_change", decision=self.rng.choice(DECISIONS), new_start=ns,
                               new_end=plus(ns, minutes=20)))
        if self.st["st"]["state"] in ("slots_offered", "reschedule_offered") and self.st["st"].get("owes") \
                and self.rng.random() < 0.8:
            self.apply(self.ev("slot_reply", intent=self.rng.choice(["confirm_slot", "reschedule", "question", "unclear"]),
                               chosen_n=self.rng.choice([1, 2, 3, 9])))
        if self.st["st"]["state"] == "conversing" and self.st["st"].get("owes") and self.rng.random() < 0.3:
            self.apply(self.ev("agent_reply", "agent", next_action=self.rng.choice(list(S.AGENT_NEXT) + ["send_money"]),
                               park_until=plus(self.now, days=5), needs_human=self.rng.random() < 0.1))

    def human(self):
        a = self.rng.choice(HUMAN)
        self.apply(self.ev("human", "human", action=a, until=plus(self.now, days=4) if a in ("pause", "park") else None))

    def step(self):
        r = self.rng.random()
        self.tick(self.rng.choice([5, 60, 600, 1440]))
        if r < 0.30:
            self.inbound()
        elif r < 0.55:
            self.timer()
        elif r < 0.60:
            self.human()
        elif r < 0.62:
            self.apply(self.ev(self.rng.choice(["bounce", "complaint", "watchdog", "step_failed"]), reason="x"))
        self.engine()
        self.deliver()

    def settled(self):
        st = self.st["st"]
        return st["state"] in S.TERMINAL or st["owner"] == "human" or st["state"] == "booked" and not st["next_at"]

    def finish(self, max_steps=80):
        """Silence from here on: the loop must reach an end by itself."""
        for _ in range(max_steps):
            if self.settled():
                return
            self.engine()
            self.deliver(crash_p=0, slow_p=0)
            if self.settled():
                return
            self.timer()
        raise AssertionError(f"flow never settled: {self.st['st']}")

    def assert_sends(self):
        keys = [k for k, _kind, _at in self.sends]
        assert len(keys) == len(set(keys)), "double send"
        count = {}
        for _k, kind, _at in self.sends:
            count[kind] = count.get(kind, 0) + 1
        assert count.get("follow_up", 0) <= config.MAX_FOLLOWUPS, count
        assert count.get("slot_nudge", 0) <= config.MAX_SLOT_NUDGES * (1 + config.MAX_RESCHEDULE_ROUNDS + 2), count
        assert count.get("closing", 0) <= 1, count
        assert count.get("reply", 0) <= self.st["n"]["rep"][1], count
        gap = timedelta(hours=config.MIN_HOURS_BETWEEN_SENDS)
        times = sorted(clock.parse(at) for _k, kind, at in self.sends if kind not in S.EXEMPT_GAP)
        times.insert(0, clock.parse(T0))                          # the first touch
        ins = [clock.parse(e["at"]) for e in self.inbound_log]
        for a, b in zip(times, times[1:]):
            if any(a < t <= b for t in ins):
                continue                                          # an answer to the lead: no gap (D95)
            assert b - a >= gap, ("two sends inside the gap", a, b)


class TestLoopProperty(unittest.TestCase):
    def test_random_sequences(self):
        rng = random.Random(SEED)
        t = time.perf_counter()
        ends = {}
        for n in range(SEQUENCES):
            sim = Sim(random.Random(rng.random()), n)
            try:
                for _ in range(rng.randint(5, 30)):
                    sim.step()
                st = sim.st["st"]
                self.assertTrue(st["state"] in S.TERMINAL or st["next_at"] or st["owner"] == "human"
                                or st["state"] in ("booked", "drafted"), st)
                sim.finish()
                sim.assert_sends()
            except AssertionError as e:
                raise AssertionError(f"sequence {n}: {e}") from e
            ends[sim.st["st"]["state"]] = ends.get(sim.st["st"]["state"], 0) + 1
        elapsed = time.perf_counter() - t
        self.assertLess(elapsed, 60, "property test too slow")
        self.assertGreaterEqual(len(ends), 6, ends)              # the generator reaches many end states


class TestLoopPropertyDB(unittest.TestCase):
    """The same idea through the real store and outbox: duplicate enqueues, crashes, a slow provider."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = core_config.DB_PATH
        core_config.DB_PATH = Path(self.tmp.name) / "p.db"
        db.init()
        clock.set_fake(T0)

    def tearDown(self):
        clock.set_fake(None)
        core_config.DB_PATH = self._db
        self.tmp.cleanup()

    def test_store_and_outbox_never_double_send(self):
        class Down(Exception):
            def __init__(self):
                super().__init__("down")
                self.retry_at = plus(clock.now_iso(), minutes=20)

        class Timeout_(Exception):
            pass
        rng = random.Random(SEED + 1)
        provider_sent: list[str] = []

        def sender(row):
            x = rng.random()
            if x < 0.05:
                raise Down()
            if x < 0.08:
                raise Timeout_("read timeout")
            if x < 0.10:
                raise ValueError("400")
            provider_sent.append(f"{row['flow_id']}|{row['step_key']}")
            return {"message_id": f"pm{len(provider_sent)}"}

        def checks(row):
            st = flowstore.load(row["flow_id"])
            if st["st"]["state"] == "suppressed" or st["st"]["owner"] == "human":
                return False, "state changed"
            return True, ""

        with mock.patch.object(outbox, "_service_unavailable", return_value=Down):
            for n in range(40):
                f = flowstore.create_flow(n + 1, n + 1, at=clock.now_iso(), tz="UTC")
                fid = f["id"]
                flowstore.step(fid, {"type": "sent", "at": clock.now_iso(), "actor": "system",
                                     "data": {"kind": "first_touch", "msg_id": "first"}})
                for _ in range(rng.randint(3, 12)):
                    clock.advance(hours=rng.choice([1, 12, 30, 80]))
                    st = flowstore.load(fid)
                    if st["st"]["state"] in S.TERMINAL or st["st"]["owner"] == "human":
                        break
                    if rng.random() < 0.4:
                        e = {"type": "inbound", "at": clock.now_iso(), "actor": "system",
                             "data": {"msg_id": f"i{rng.random()}", "intent": rng.choice(["question", "objection",
                                                                                         "unclear", "auto_reply"]),
                                      "confidence": 0.9, "risk_flags": []}}
                    elif st["st"].get("next_at") and st["st"]["next_at"] <= clock.now_iso():
                        e = {"type": "timer", "at": clock.now_iso(), "actor": "system",
                             "data": {"kind": st["st"]["next_act"]}}
                    else:
                        continue
                    _new, effects = flowstore.step(fid, e)
                    for eff in effects:
                        if eff["do"] == "cancel_outbox":
                            outbox.cancel(fid)
                        if eff["do"] == "write":
                            for _dup in range(rng.choice([1, 1, 2])):          # duplicate workers
                                outbox.enqueue(fid, eff["step_key"], eff["msg"], None, eff.get("not_before"))
                    for res in outbox.send_due(sender, checks=checks):
                        if res["status"] == "sent":
                            flowstore.step(res["flow_id"], {"type": "sent", "at": clock.now_iso(), "actor": "system",
                                                            "data": {"kind": res["kind"],
                                                                     "msg_id": res["provider_message_id"]}})
                    if rng.random() < 0.1:                                       # crash: lease left behind
                        outbox._claim(1)
                self.assertFalse(flowstore.drift(fid))
        self.assertEqual(len(provider_sent), len(set(provider_sent)), "double send")
        with db.connect() as c:
            sent_rows = c.execute("SELECT COUNT(*) FROM outbox WHERE status='sent'").fetchone()[0]
        self.assertEqual(sent_rows, len(provider_sent))


if __name__ == "__main__":
    unittest.main()
