"""Booked-call change tests (section 7A, Definition of done item 10): fake calendar, fake clock, temp DB.
Run: python -m unittest tests.test_booked_change -v"""
from __future__ import annotations

import json
from datetime import timedelta

from leadengine import db
from leadengine.flow import booked_change, booking, clock, slots
from leadengine.flow.calendar.base import iso, utc

try:
    from tests.test_slots import Base, ist
except ImportError:
    from test_slots import Base, ist

LEAD = "dana@acme.example"


def rows(sql, *a):
    with db.connect() as c:
        return [dict(r) for r in c.execute(sql, a)]


def push(minutes, late=None):
    ch = {"kind": "push_start", "push_minutes": minutes, "is_request": True}
    if late is not None:
        ch["late_minutes"] = late
    return {"intent": "change_booked_call", "change": ch}


class ChangeBase(Base):
    CALL = ist(2027, 1, 5, 16, 0)            # Tuesday 16:00-16:20 IST = 10:30 GMT
    NOW = ist(2027, 1, 5, 15, 30)             # 30 minutes before: inside the live window
    TZ = "Europe/London"

    def setUp(self):
        super().setUp()
        self.fid = self.make_flow("Acme", tz=self.TZ)
        self.ev = self.book_at(self.CALL)

    def book_at(self, start, fid=None):
        fid = fid or self.fid
        end = start + timedelta(minutes=20)
        ev = self.cal.create_event(start, end, "Sprinto call: Acme", LEAD, f"Ref: {fid}")
        with db.connect() as c:
            c.execute("INSERT INTO bookings(flow_id, calendar_event_id, invite_uid, start_utc, end_utc, meeting_link, "
                      "attendee_email, status, created_at) VALUES (?,?,?,?,?,?,?,'booked',?)",
                      (fid, ev["id"], ev["invite_uid"], iso(start), iso(end), ev["link"], LEAD, clock.now_iso()))
            c.execute("INSERT INTO calendar_holds(flow_id, calendar_id, start_utc, end_utc, event_id, status, created_at) "
                      "VALUES (?,?,?,?,?,'converted',?)", (fid, "primary", iso(start), iso(end), ev["id"], clock.now_iso()))
        return ev["id"]

    def handle(self, classified, sender=LEAD, state=None):
        return booked_change.handle(self.fid, classified, sender, state if state is not None else self.state(self.fid))

    def event(self):
        return self.cal.events.get(self.ev)

    def assert_untouched(self):
        self.assertEqual(self.event()["start"], self.CALL)
        self.assertFalse([c for c in self.cal.calls if c[0] == "patch_event"])


class LateAndPushTests(ChangeBase):
    def test_running_late_without_request_only_acknowledges(self):
        r = self.handle({"intent": "change_booked_call", "change": {"kind": "running_late", "late_minutes": 10,
                                                                     "is_request": False}})
        self.assertEqual(r["decision"], "ack_only")
        self.assert_untouched()
        self.assertEqual(rows("SELECT decision FROM booking_changes")[0]["decision"], "ack_only")

    def test_more_than_15_late_is_a_move_by_that_number(self):
        r = self.handle({"change": {"kind": "running_late", "late_minutes": 20, "is_request": False}})
        self.assertEqual(r["decision"], "accepted")
        self.assertEqual(r["new_start"], iso(self.CALL + timedelta(minutes=20)))

    def test_push_15_when_free_moves_the_same_event(self):
        r = self.handle(push(15, late=10))
        self.assertEqual(r["decision"], "accepted")
        new = self.CALL + timedelta(minutes=15)                 # 15 as written, never 10 + 15
        self.assertEqual(r["new_start"], iso(new))
        self.assertEqual(self.event()["start"], new)            # same event id, patched
        self.assertEqual(len([e for e in self.cal.events.values() if e["kind"] == "event"]), 1)
        self.assertEqual(rows("SELECT start_utc, status FROM bookings")[0], {"start_utc": iso(new), "status": "moved"})
        self.assertEqual(rows("SELECT start_utc FROM calendar_holds WHERE status='converted'")[0]["start_utc"], iso(new))
        brief = json.loads(rows("SELECT prep_brief_json FROM bookings")[0]["prep_brief_json"])
        self.assertEqual(brief["call_start"], iso(new))
        self.assertIn("Was: Tuesday 5 January, 4:00 pm IST (10:30 am GMT)", r["rendered"])
        self.assertIn("Now: Tuesday 5 January, 4:15 pm IST (10:45 am GMT)", r["rendered"])
        self.assertIn(self.cal.events[self.ev]["link"], r["rendered"])
        self.assertTrue(r["crm_note"].startswith("moved by lead"))
        self.assertTrue(all(r["checks"][k] for k in ("sender", "no_collision", "after_gap", "my_window",
                                                     "lead_hours", "not_past", "change_limit")))
        self.assertTrue(r["urgent"])                            # inside the live window
        ch = rows("SELECT * FROM booking_changes")[0]
        self.assertEqual((ch["decision"], ch["original_start"], ch["new_start"]), ("accepted", iso(self.CALL), iso(new)))
        self.assertEqual(slots.check_times_in_text(r["rendered"], [{"start": self.CALL}, {"start": new}], self.TZ), [])

    def test_meeting_20_minutes_after_new_end_counters(self):
        new_end = self.CALL + timedelta(minutes=35)
        self.cal.add_event(new_end + timedelta(minutes=20), new_end + timedelta(minutes=50), "Call with Priya at Globex",
                           attendees=["priya@globex.example"])
        r = self.handle(push(15))
        self.assertEqual(r["decision"], "countered")
        self.assertFalse(r["checks"]["after_gap"])
        self.assertTrue(r["checks"]["no_collision"])
        self.assert_untouched()
        self.assertTrue(r["round"])
        self.assertTrue(1 <= len(r["alternatives"]) <= 3)
        busy = self.cal.busy(self.NOW - timedelta(days=1), self.NOW + timedelta(days=30))
        for a in r["alternatives"]:
            self.assertEqual(slots.slot_problems(a["start"], busy, now=clock.now(), lead_tz=self.TZ, check_notice=False,
                                                 exclude_ids={self.ev}), [])
        # never says why: no title, no attendee in what the lead sees; privacy terms handed to the validator
        self.assertNotIn("Globex", r["rendered"])
        self.assertNotIn("Priya", r["rendered"])
        self.assertIn("Call with Priya at Globex", r["privacy_terms"])
        self.assertIn("priya@globex.example", r["privacy_terms"])
        self.assertEqual(slots.check_times_in_text(r["rendered"], r["alternatives"], self.TZ), [])

    def test_direct_overlap_counters(self):
        self.cal.add_event(self.CALL + timedelta(minutes=25), self.CALL + timedelta(minutes=55), "Sync")
        r = self.handle(push(15))
        self.assertEqual(r["decision"], "countered")
        self.assertFalse(r["checks"]["no_collision"])
        self.assert_untouched()

    def test_push_past_my_window_escalates(self):
        self.cal.delete_event(self.ev)
        self.CALL = ist(2027, 1, 5, 18, 30)
        clock.set_fake(ist(2027, 1, 5, 17, 0))
        with db.connect() as c:
            c.execute("DELETE FROM bookings")
            c.execute("DELETE FROM calendar_holds")
        self.ev = self.book_at(self.CALL)
        r = self.handle(push(30))                                # 19:00-19:20 ends after 19:00
        self.assertEqual(r["decision"], "escalated")
        self.assertFalse(r["checks"]["my_window"])
        self.assertTrue(r["urgent"])
        self.assert_untouched()

    def test_push_of_45_is_a_full_move_with_the_one_hour_rule(self):
        new_end = self.CALL + timedelta(minutes=65)
        self.cal.add_event(new_end + timedelta(minutes=40), new_end + timedelta(minutes=70), "Later")  # 40 min gap
        r = self.handle(push(45))
        self.assertFalse(r["checks"]["short_push"])
        self.assertEqual(r["decision"], "countered")              # a short push would have allowed 30 min
        self.assertIn("buffer", r["checks"]["full_rules"])
        self.assert_untouched()

    def test_push_of_45_when_clear_is_accepted(self):
        r = self.handle(push(45))
        self.assertEqual(r["decision"], "accepted")
        self.assertEqual(self.event()["start"], self.CALL + timedelta(minutes=45))


class GuardTests(ChangeBase):
    def test_different_sender_escalates_and_nothing_moves(self):
        r = self.handle(push(15), sender="Assistant <pa@acme.example>")
        self.assertEqual(r["decision"], "escalated")
        self.assertTrue(r["urgent"])
        self.assertFalse(r["checks"]["sender"])
        self.assert_untouched()
        self.assertEqual(r["rendered"], "")

    def test_known_sender_is_accepted(self):
        fid = self.make_flow("Bolt", tz=self.TZ, known=["pa@bolt.example"])
        self.fid = fid
        self.ev = self.book_at(ist(2027, 1, 6, 16, 0), fid)
        r = self.handle(push(15), sender="pa@bolt.example")
        self.assertTrue(r["checks"]["sender"])

    def test_fourth_change_escalates(self):
        st = self.state(self.fid)
        st["n"]["chg"] = [3, 3]
        r = self.handle(push(15), state=st)
        self.assertEqual(r["decision"], "escalated")
        self.assertFalse(r["checks"]["change_limit"])
        self.assert_untouched()

    def test_calendar_is_the_truth_when_moved_by_hand(self):
        moved = self.CALL + timedelta(hours=1)                   # Shreyansh moved it to 17:00
        self.cal.move_by_hand(self.ev, moved, moved + timedelta(minutes=20))
        r = self.handle(push(15))
        self.assertEqual(r["original_start"], iso(moved))
        self.assertEqual(r["new_start"], iso(moved + timedelta(minutes=15)))
        self.assertTrue(r["checks"]["moved_by_hand"])
        self.assertEqual(r["decision"], "accepted")

    def test_event_gone_escalates(self):
        self.cal.events.pop(self.ev)
        r = self.handle(push(15))
        self.assertEqual(r["decision"], "escalated")
        self.assertFalse(r["checks"]["event_exists"])

    def test_calendar_unreadable_escalates(self):
        self.cal.fail("busy")
        r = self.handle(push(15))
        self.assertEqual(r["decision"], "escalated")
        self.assert_untouched()

    def test_five_minutes_before_is_urgent(self):
        clock.set_fake(self.CALL - timedelta(minutes=5))
        r = self.handle({"change": {"kind": "running_late", "late_minutes": 5}})
        self.assertTrue(r["urgent"])
        self.assertEqual(r["minutes_to_call"], 5)
        self.assertEqual(r["decision"], "ack_only")
        # outside the live window it is not urgent
        clock.set_fake(self.CALL - timedelta(hours=5))
        self.assertFalse(self.handle({"change": {"kind": "running_late", "late_minutes": 5}})["urgent"])


class MoveTests(ChangeBase):
    TZ = "Asia/Singapore"
    NOW = ist(2027, 1, 5, 10, 0)                                  # Tuesday 12:30 in Singapore

    def test_7pm_my_time_tomorrow_converts_and_validates(self):
        r = self.handle({"change": {"kind": "move_other_day", "text": "Can we do 7pm my time tomorrow?"}})
        want = ist(2027, 1, 6, 16, 30)                            # Wed 19:00 SGT = 16:30 IST
        self.assertEqual(r["new_start"], iso(want))
        self.assertEqual(r["decision"], "accepted")
        self.assertEqual(self.event()["start"], want)

    def test_7pm_tomorrow_with_my_calendar_busy_counters(self):
        self.cal.add_event(ist(2027, 1, 6, 17, 30), ist(2027, 1, 6, 18, 0), "Dentist")
        r = self.handle({"change": {"kind": "move_other_day", "text": "Can we do 7pm my time tomorrow?"}})
        self.assertEqual(r["decision"], "countered")
        self.assertIn("buffer", r["checks"]["full_rules"])
        self.assertTrue(r["alternatives"])

    def test_zone_unknown_asks_to_clarify(self):
        fid = self.make_flow("Cyan", tz=None)
        self.fid = fid
        self.ev = self.book_at(ist(2027, 1, 6, 16, 0), fid)
        r = self.handle({"change": {"kind": "move_other_day", "text": "7pm tomorrow?"}})
        self.assertEqual(r["decision"], "clarify")
        self.assertEqual(r["reason"], "zone_unknown")

    def test_stated_zone_is_used(self):
        r = self.handle({"change": {"kind": "move_other_day", "text": "tomorrow 4:30pm IST"}})
        self.assertEqual(r["new_start"], iso(ist(2027, 1, 6, 16, 30)))

    def test_time_without_am_pm_is_ambiguous(self):
        r = self.handle({"change": {"kind": "move_other_day", "text": "tomorrow at 7"}})
        self.assertEqual(r["decision"], "clarify")


class OtherKindTests(ChangeBase):
    def test_invite_reply_resolves_by_uid(self):
        fid = self.make_flow("Bolt", tz=self.TZ)
        booking.offer(fid, self.TZ, "sig")
        res = booking.confirm(fid, 1)
        got = rows("SELECT flow_id FROM flow_keys WHERE key_type='invite_uid' AND key_value=?", res["invite_uid"])
        self.assertEqual(got, [{"flow_id": fid}])

    def test_cancel(self):
        r = self.handle({"change": {"kind": "cancel"}})
        self.assertEqual(r["decision"], "cancel")
        self.assertIsNone(self.event())
        self.assertEqual(rows("SELECT status FROM bookings")[0]["status"], "cancelled")
        self.assertEqual(rows("SELECT status FROM calendar_holds")[0]["status"], "released")

    def test_missed_call_offers_new_slots(self):
        clock.set_fake(self.CALL + timedelta(minutes=40))
        r = self.handle({"change": {"kind": "missed_call"}})
        self.assertEqual(r["decision"], "missed")
        self.assertGreaterEqual(len(r["alternatives"]), 2)
        self.assertTrue(r["round"])
        self.assertEqual(rows("SELECT status FROM bookings")[0]["status"], "booked")   # no automatic no-show

    def test_late_message_after_the_call_is_missed(self):
        clock.set_fake(self.CALL + timedelta(minutes=40))
        r = self.handle(push(15))
        self.assertEqual(r["decision"], "missed")

    def test_link_problem(self):
        r = self.handle({"change": {"kind": "join_problem"}})
        self.assertEqual(r["decision"], "join_help")
        self.assertTrue(r["urgent"])
        self.assertEqual(r["link"], self.cal.events[self.ev]["link"])
        self.assert_untouched()

    def test_every_decision_is_recorded(self):
        self.handle({"change": {"kind": "running_late", "late_minutes": 5}})
        self.handle(push(15), sender="x@y.com")
        self.assertEqual([r["decision"] for r in rows("SELECT decision FROM booking_changes ORDER BY id")],
                         ["ack_only", "escalated"])
        self.assertIn("sender", json.loads(rows("SELECT checks_json FROM booking_changes")[1]["checks_json"]))


if __name__ == "__main__":
    import unittest
    unittest.main()
