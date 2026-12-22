"""Slot selection tests (section 7, Definition of done item 5): fake calendar, fake clock, temp DB.

Run: python -m unittest tests.test_slots -v"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from leadengine import config, db
from leadengine.flow import booking, clock, slots
from leadengine.flow import calendar as cal
from leadengine.flow import config as fc

IST = ZoneInfo("Asia/Kolkata")


def ist(y, m, d, h, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=IST).astimezone(timezone.utc)


def local(dt, tz="Asia/Kolkata") -> datetime:
    return dt.astimezone(ZoneInfo(tz))


DEFAULTS = dict(CALENDAR_PROVIDER="fake", MY_TZ="Asia/Kolkata", CALL_MINUTES=20, BUFFER_BEFORE_MIN=60,
                BUFFER_AFTER_MIN=60, MY_CALL_WINDOWS="Mon-Fri 10:00-13:00,15:00-19:00",
                LEAD_REASONABLE_HOURS="09:00-18:30", MIN_NOTICE_HOURS=24, MAX_AHEAD_BUSINESS_DAYS=10,
                SLOTS_OFFERED=3, MAX_SLOTS_PER_DAY=2, MIN_GAP_SAME_DAY_HOURS=3, HOLD_HOURS=48,
                CALENDARS_TO_CHECK=["primary"], MY_HOLIDAYS=[], SHORT_PUSH_MAX_MIN=30,
                SHORT_PUSH_MIN_AFTER_GAP_MIN=30, MAX_BOOKED_CHANGES=3, LIVE_WINDOW_BEFORE_MIN=120,
                LIVE_WINDOW_AFTER_MIN=30, NO_SHOW_MARK_AFTER_MIN=20)


class Base(unittest.TestCase):
    """Temp DB, default settings, fake clock at Monday 4 January 2027 09:00 IST, a fresh fake calendar."""
    NOW = ist(2027, 1, 4, 9, 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db_path = config.DB_PATH
        self._demo = config.DEMO
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        self._saved = {k: getattr(fc, k) for k in DEFAULTS}
        for k, v in DEFAULTS.items():
            setattr(fc, k, list(v) if isinstance(v, list) else v)
        clock.set_fake(self.NOW)
        self.cal = cal.reset_fake()
        self.rid = db.start_run("test")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(fc, k, v)
        clock.set_fake(None)
        config.DB_PATH = self._db_path
        config.DEMO = self._demo
        cal.reset_fake()
        self.tmp.cleanup()

    def make_flow(self, name="Acme", email=None, tz=None, known=(), title="Head of Compliance", chg=0) -> str:
        dom = f"{name.lower()}.example"
        email = email or f"dana@{dom}"
        cid = db.save_company({"name": name, "website": f"https://{dom}/", "domain": dom, "run_id": self.rid,
                               "source": "TechCrunch", "headline": f"{name} raises $20M Series A",
                               "status": "qualified", "score": 80, "tier": "Hot",
                               "evidence": {"compliance": {"value": "in_progress", "evidence": [
                                   {"text": "Our SOC 2 audit is underway", "url": f"https://{dom}/security"}]}}})
        db.save_contacts(cid, self.rid, [{"name": "Dana Lee", "title": title, "email": email, "is_primary": True}])
        with db.connect() as c:
            ct = c.execute("SELECT id FROM contacts WHERE company_id=?", (cid,)).fetchone()[0]
        fid = f"fl_TEST{name.upper()}"
        state = {"id": fid, "rev": 1, "v": 1,
                 "who": {"co": cid, "ct": ct, "name": "Dana Lee", "tz": tz, "email": "verified",
                         "known_senders": [email, *known]},
                 "st": {"state": "interested"}, "n": {"chg": [chg, 3]},
                 "msgs": {"cols": ["i", "dir", "at", "intent", "conf", "sum"],
                          "rows": [[1, "out", "2027-01-01T05:00:00Z", None, None, "first email, audit angle"],
                                   [2, "in", "2027-01-02T05:00:00Z", "interested", 0.95, "happy to talk"]]},
                 "facts": {"asked": ["what the call covers"], "pains": ["audit in progress"]}}
        with db.connect() as c:
            c.execute("INSERT INTO flow_state(flow_id, company_id, contact_id, rev, state_json, state_hash, active, "
                      "created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
                      (fid, cid, ct, 1, json.dumps(state), "h", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00Z"))
        return fid

    def state(self, fid) -> dict:
        with db.connect() as c:
            return json.loads(c.execute("SELECT state_json FROM flow_state WHERE flow_id=?", (fid,)).fetchone()[0])

    def busy(self):
        return self.cal.busy(self.NOW - timedelta(days=1), self.NOW + timedelta(days=40))

    def valid(self, s, **kw):
        return slots.is_valid(s, self.busy(), now=clock.now(), **kw)


class BufferTests(Base):
    SLOT = ist(2027, 1, 5, 16, 0)        # Tuesday 16:00-16:20 IST

    def test_event_45_minutes_before_rules_out(self):
        self.cal.add_event(ist(2027, 1, 5, 14, 30), ist(2027, 1, 5, 15, 15), "Board prep")   # ends 45 min before
        self.assertFalse(self.valid(self.SLOT))
        self.assertIn("buffer", slots.slot_problems(self.SLOT, self.busy(), now=clock.now()))

    def test_event_45_minutes_after_rules_out(self):
        self.cal.add_event(ist(2027, 1, 5, 17, 5), ist(2027, 1, 5, 17, 30), "1:1")             # 45 min after end
        self.assertFalse(self.valid(self.SLOT))

    def test_exactly_60_minutes_clear_on_both_sides_is_allowed(self):
        self.cal.add_event(ist(2027, 1, 5, 14, 0), ist(2027, 1, 5, 15, 0), "Before")           # ends 60 before
        self.cal.add_event(ist(2027, 1, 5, 17, 20), ist(2027, 1, 5, 18, 0), "After")           # starts 60 after
        self.assertTrue(self.valid(self.SLOT))

    def test_tentative_event_counts(self):
        self.cal.add_event(ist(2027, 1, 5, 16, 30), ist(2027, 1, 5, 17, 0), "Maybe", kind="tentative")
        self.assertFalse(self.valid(self.SLOT))

    def test_buffer_never_relaxed_to_make_slots(self):
        # every day blocked except a gap of 90 minutes: never enough for 60 + 20 + 60
        d = date(2027, 1, 5)
        while d <= date(2027, 1, 30):
            self.cal.add_event(datetime.combine(d, datetime.min.time(), IST),
                               datetime.combine(d, datetime.min.time(), IST) + timedelta(hours=16), "busy")
            self.cal.add_event(datetime.combine(d, datetime.min.time(), IST) + timedelta(hours=17, minutes=30),
                               datetime.combine(d, datetime.min.time(), IST) + timedelta(hours=24), "busy")
            d += timedelta(days=1)
        self.assertIsNone(slots.pick(self.busy(), now=clock.now()))


class CalendarShapeTests(Base):
    def test_all_day_event_blocks_the_day(self):
        self.cal.add_all_day(date(2027, 1, 5), title="Offsite", kind="all_day")
        v = slots.valid_slots(self.busy(), now=clock.now())
        self.assertTrue(v)
        self.assertFalse([s for s in v if local(s["start"]).date() == date(2027, 1, 5)])

    def test_out_of_office_blocks(self):
        self.cal.add_ooo(datetime(2027, 1, 6, 0, 0, tzinfo=IST), datetime(2027, 1, 8, 0, 0, tzinfo=IST))
        v = slots.valid_slots(self.busy(), now=clock.now())
        self.assertFalse([s for s in v if local(s["start"]).date() in (date(2027, 1, 6), date(2027, 1, 7))])

    def test_weekends_and_holidays(self):
        fc.MY_HOLIDAYS = ["2027-01-06"]
        v = slots.valid_slots(self.busy(), now=clock.now(), lead_tz="Europe/London",
                              lead_holidays=["2027-01-07"])
        days = {local(s["start"]).date() for s in v}
        self.assertFalse([d for d in days if d.weekday() >= 5])
        self.assertNotIn(date(2027, 1, 6), days)
        self.assertNotIn(date(2027, 1, 7), days)
        self.assertIn(date(2027, 1, 5), days)

    def test_notice_next_business_day_and_max_ahead(self):
        v = slots.valid_slots([], now=clock.now())
        first, last = local(v[0]["start"]), local(v[-1]["start"])
        self.assertEqual(first.date(), date(2027, 1, 5))                 # never today
        self.assertGreaterEqual(v[0]["start"], clock.now() + timedelta(hours=24))
        self.assertEqual(last.date(), date(2027, 1, 18))                  # 10 business days ahead
        for s in v:
            self.assertIn(local(s["start"]).minute, (0, 30))
            self.assertTrue(slots.is_valid(s["start"], [], now=clock.now()))

    def test_friday_notice_skips_weekend(self):
        clock.set_fake(ist(2027, 1, 8, 17, 0))   # Friday evening
        v = slots.valid_slots([], now=clock.now())
        self.assertEqual(local(v[0]["start"]).date(), date(2027, 1, 11))   # Monday, the next business day

    def test_lead_hours_when_zone_known(self):
        v = slots.valid_slots([], now=clock.now(), lead_tz="Europe/London")
        for s in v:
            ls, le = local(s["start"], "Europe/London"), local(s["end"], "Europe/London")
            self.assertGreaterEqual(ls.hour * 60 + ls.minute, 9 * 60)
            self.assertLessEqual(le.hour * 60 + le.minute, 18 * 60 + 30)

    def test_dst_change_in_lead_zone(self):
        """America/New_York moves to EDT on Sunday 14 March 2027; IST does not change."""
        fc.MY_CALL_WINDOWS = "Mon-Fri 18:00-23:00"
        clock.set_fake(ist(2027, 3, 10, 9, 0))   # Wednesday
        v = slots.valid_slots([], now=clock.now(), lead_tz="America/New_York")
        starts = {local(s["start"]).replace(tzinfo=None) for s in v}
        # Friday 12 March (EST, UTC-5): 18:30 IST = 08:00 am New York -> too early; 19:30 IST = 9:00 am is fine
        self.assertNotIn(datetime(2027, 3, 12, 18, 30), starts)
        self.assertIn(datetime(2027, 3, 12, 19, 30), starts)
        # Monday 15 March (EDT, UTC-4): 18:30 IST = 9:00 am New York -> fine now
        self.assertIn(datetime(2027, 3, 15, 18, 30), starts)
        for s in v:
            ny = local(s["start"], "America/New_York")
            self.assertGreaterEqual(ny.hour * 60 + ny.minute, 9 * 60)
        before = slots.render([{"start": ist(2027, 3, 12, 19, 30)}], "America/New_York")
        after = slots.render([{"start": ist(2027, 3, 15, 18, 30)}], "America/New_York")
        self.assertEqual(before, "1. Friday 12 March, 7:30 pm IST (9:00 am EST)")
        self.assertEqual(after, "1. Monday 15 March, 6:30 pm IST (9:00 am EDT)")

    def test_lead_zone_unknown(self):
        got = slots.pick([], now=clock.now(), lead_tz=None)
        self.assertEqual(len(got), 3)
        text = slots.render(got, None)
        self.assertNotIn("(", text)
        self.assertEqual(text.count("IST"), 3)
        for s in got:                      # inside my windows only
            h = local(s["start"]).hour
            self.assertTrue(10 <= h < 13 or 15 <= h < 19)


class ChooseTests(Base):
    def test_three_on_two_plus_days_max_two_a_day_three_hours_apart(self):
        got = slots.pick([], now=clock.now(), lead_tz="Europe/London")
        self.assertEqual(len(got), 3)
        days = [local(s["start"]).date() for s in got]
        self.assertGreaterEqual(len(set(days)), 2)
        for d in set(days):
            same = sorted(s["start"] for s in got if local(s["start"]).date() == d)
            self.assertLessEqual(len(same), 2)
            if len(same) == 2:
                self.assertGreaterEqual(same[1] - same[0], timedelta(hours=3))
        self.assertEqual([s["start"] for s in got], sorted(s["start"] for s in got))

    def test_prefers_tuesday_to_thursday_and_mixes_time_of_day(self):
        got = slots.pick([], now=clock.now(), lead_tz="Europe/London")
        self.assertTrue(all(local(s["start"], "Europe/London").weekday() in (1, 2, 3) for s in got))
        early = {local(s["start"], "Europe/London").hour < 13 for s in got}
        self.assertEqual(early, {True, False})

    def test_deterministic(self):
        a = slots.pick([], now=clock.now(), lead_tz="Europe/London")
        b = slots.pick([], now=clock.now(), lead_tz="Europe/London")
        self.assertEqual(a, b)

    def test_avoids_monday_morning_and_friday_afternoon_in_lead_time(self):
        clock.set_fake(ist(2027, 1, 7, 9, 0))      # Thursday: next days are Fri, Mon, Tue...
        fc.MAX_AHEAD_BUSINESS_DAYS = 2              # only Friday and Monday are possible
        valid = slots.valid_slots([], now=clock.now(), lead_tz="Asia/Kolkata")
        got = slots.choose(valid, 3, lead_tz="Asia/Kolkata", now=clock.now())
        self.assertEqual(len(got), 3)
        for s in got:
            l = local(s["start"])
            self.assertFalse(l.weekday() == 0 and l.hour < 11, l)
            self.assertFalse(l.weekday() == 4 and l.hour >= 15, l)

    def test_fewer_than_three_offers_two(self):
        fc.MY_CALL_WINDOWS = "Mon-Fri 10:00-10:20"
        fc.MAX_AHEAD_BUSINESS_DAYS = 2              # Tuesday and Wednesday only
        got = slots.pick([], now=clock.now())
        self.assertEqual(len(got), 2)

    def test_fewer_than_two_widens_once(self):
        fc.MY_CALL_WINDOWS = "Mon-Fri 10:00-10:20"
        fc.MAX_AHEAD_BUSINESS_DAYS = 2
        self.cal.add_all_day(date(2027, 1, 6))      # Wednesday gone: one slot left -> widen by 5 business days
        got = slots.pick(self.busy(), now=clock.now())
        self.assertGreaterEqual(len(got), 2)
        self.assertTrue(any(local(s["start"]).date() > date(2027, 1, 6) for s in got))

    def test_still_fewer_than_two_goes_to_a_person(self):
        self.cal.add_ooo(ist(2027, 1, 4, 0, 0), ist(2027, 2, 15, 0, 0))
        self.assertIsNone(slots.pick(self.busy(), now=clock.now()))


class RenderAndCheckTests(Base):
    SL = [{"n": 1, "start": ist(2027, 1, 7, 18, 30)}, {"n": 2, "start": ist(2027, 1, 8, 10, 0)}]

    def test_render_format(self):
        txt = slots.render(self.SL, "America/New_York")
        self.assertEqual(txt.splitlines()[0], "1. Thursday 7 January, 6:30 pm IST (8:00 am EST)")
        self.assertEqual(txt.splitlines()[1],
                         "2. Friday 8 January, 10:00 am IST (Thursday 7 January, 11:30 pm EST)")

    def test_times_in_text_match_exactly(self):
        body = f"Thanks for agreeing to talk.\n\n{slots.render(self.SL, 'Europe/London')}\n\nReply with a number."
        self.assertEqual(slots.check_times_in_text(body, self.SL, "Europe/London"), [])

    def test_extra_time_is_caught(self):
        body = "How about 5pm instead?\n" + slots.render(self.SL, "Europe/London")
        self.assertTrue(slots.check_times_in_text(body, self.SL, "Europe/London"))

    def test_missing_slot_is_caught(self):
        body = slots.render(self.SL[:1], "Europe/London")
        probs = slots.check_times_in_text(body, self.SL, "Europe/London")
        self.assertTrue(any("missing" in p for p in probs))

    def test_changed_order_is_caught(self):
        lines = slots.render(self.SL, "Europe/London").splitlines()
        body = "\n".join(reversed(lines))
        self.assertTrue(slots.check_times_in_text(body, self.SL, "Europe/London"))

    def test_relative_day_and_other_date_caught(self):
        base = slots.render(self.SL, "Europe/London")
        self.assertTrue(slots.check_times_in_text("Talk tomorrow!\n" + base, self.SL, "Europe/London"))
        self.assertTrue(slots.check_times_in_text("Or Monday 11 January?\n" + base, self.SL, "Europe/London"))

    def test_zoneinfo_has_data(self):
        self.assertEqual(datetime(2027, 1, 1, tzinfo=ZoneInfo("Asia/Kolkata")).utcoffset(), timedelta(hours=5, minutes=30))


class FailClosedTests(Base):
    def test_calendar_failure_offers_nothing(self):
        fid = self.make_flow()
        self.cal.fail("busy")
        self.assertIsNone(booking.offer(fid, "Europe/London", "signature"))
        self.assertIn("calendar_error", booking.last_reason(fid))
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM calendar_holds").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM slot_offers").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
