"""Booking tests (section 7: holds, re-checks, confirm, never double-book) and the Google adapter
(mocked httpx, no network). Run: python -m unittest tests.test_booking -v"""
from __future__ import annotations

import json
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

import httpx

from leadengine import config, fetch
from leadengine import db
from leadengine.flow import booking, clock, slots
from leadengine.flow import calendar as cal
from leadengine.flow import config as fc
from leadengine.flow.calendar import google
from leadengine.flow.calendar.base import CalendarNotConnected, NOT_CONNECTED, utc
from leadengine.outreach import settings
from leadengine.outreach.senders import gmail

try:
    from tests.test_slots import Base, ist, local
except ImportError:                      # run from inside tests/
    from test_slots import Base, ist, local


def rows(sql, *a):
    with db.connect() as c:
        return [dict(r) for r in c.execute(sql, a)]


class OfferTests(Base):
    def test_offer_places_named_holds_and_records_the_offer(self):
        fid = self.make_flow("Acme")
        got = booking.offer(fid, "Europe/London", "signature")
        self.assertEqual(len(got), 3)
        holds = [e for e in self.cal.events.values() if e["kind"] == "hold"]
        self.assertEqual(len(holds), 3)
        self.assertTrue(all(h["title"] == "HOLD: call with Acme" for h in holds))
        db_holds = rows("SELECT * FROM calendar_holds WHERE flow_id=?", fid)
        self.assertEqual({h["status"] for h in db_holds}, {"held"})
        self.assertEqual(db_holds[0]["expires_at"], clock.iso(clock.now() + timedelta(hours=48)))
        off = rows("SELECT * FROM slot_offers WHERE flow_id=?", fid)
        self.assertEqual(len(off), 1)
        self.assertEqual((off[0]["lead_tz"], off[0]["lead_tz_src"], off[0]["status"]),
                         ("Europe/London", "signature", "open"))
        self.assertEqual([s["n"] for s in json.loads(off[0]["slots_json"])], [1, 2, 3])

    def test_back_to_back_holds_from_two_leads(self):
        a, b = self.make_flow("Acme"), self.make_flow("Bolt")
        sa = booking.offer(a, "Europe/London", "sig")
        sb = booking.offer(b, "Europe/London", "sig")
        self.assertTrue(sa and sb)
        for x in sa:
            for y in sb:
                self.assertNotEqual(x["start"], y["start"])
                gap = abs(utc(x["start"]) - utc(y["start"]))
                self.assertGreaterEqual(gap, timedelta(minutes=20 + 60), (x, y))   # buffer between holds too

    def test_db_hold_of_another_lead_blocks_even_if_calendar_lost_it(self):
        a, b = self.make_flow("Acme"), self.make_flow("Bolt")
        sa = booking.offer(a, "Europe/London", "sig")
        self.cal.events = {k: v for k, v in self.cal.events.items() if v["kind"] != "hold"}   # listing missed them
        sb = booking.offer(b, "Europe/London", "sig")
        self.assertFalse({x["start"] for x in sa} & {y["start"] for y in sb})

    def test_unique_hold_key_prevents_double_hold(self):
        a, b = self.make_flow("Acme"), self.make_flow("Bolt")
        sa = booking.offer(a, "Europe/London", "sig")
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            self.assertFalse(booking._claim_hold(c, b, sa[0]["start"], sa[0]["end"], "2099-01-01T00:00:00Z",
                                                 clock.now_iso()))

    def test_hold_failure_fails_closed(self):
        fid = self.make_flow()
        self.cal.fail("create_hold")
        self.assertIsNone(booking.offer(fid, "Europe/London", "sig"))
        self.assertEqual(rows("SELECT * FROM calendar_holds WHERE status='held'"), [])
        self.assertEqual([e for e in self.cal.events.values() if e["kind"] == "hold"], [])

    def test_reoffer_releases_previous_holds(self):
        fid = self.make_flow()
        booking.offer(fid, "Europe/London", "sig")
        booking.offer(fid, "Europe/London", "sig")
        self.assertEqual(len([e for e in self.cal.events.values() if e["kind"] == "hold"]), 3)
        self.assertEqual(len(rows("SELECT * FROM slot_offers WHERE flow_id=? AND status='open'", fid)), 1)

    def test_expire_and_release(self):
        fid = self.make_flow()
        booking.offer(fid, "Europe/London", "sig")
        self.assertEqual(booking.expire_holds(clock.now() + timedelta(hours=47)), 0)
        self.assertEqual(booking.expire_holds(clock.now() + timedelta(hours=48)), 3)
        self.assertEqual([e for e in self.cal.events.values() if e["kind"] == "hold"], [])
        self.assertEqual(rows("SELECT status FROM slot_offers")[0]["status"], "expired")
        fid2 = self.make_flow("Bolt")
        booking.offer(fid2, "Europe/London", "sig")
        self.assertEqual(booking.release(fid2), 3)
        self.assertEqual(rows("SELECT COUNT(*) n FROM calendar_holds WHERE status='held'")[0]["n"], 0)

    def test_expired_hold_start_can_be_reused(self):
        a, b = self.make_flow("Acme"), self.make_flow("Bolt")
        sa = booking.offer(a, "Europe/London", "sig")
        booking.expire_holds(clock.now() + timedelta(hours=49))
        sb = booking.offer(b, "Europe/London", "sig")
        self.assertEqual([x["start"] for x in sa], [x["start"] for x in sb])


class ConfirmTests(Base):
    def test_confirm_books_with_link_releases_holds_stores_keys_and_brief(self):
        fid = self.make_flow("Acme")
        got = booking.offer(fid, "Europe/London", "sig")
        res = booking.confirm(fid, 2)
        self.assertEqual(res["status"], "booked")
        self.assertEqual(res["start"], got[1]["start"])
        self.assertTrue(res["link"].startswith("https://"))
        self.assertEqual(res["att"], "dana@acme.example")
        evs = list(self.cal.events.values())
        self.assertEqual(len(evs), 1)                        # holds gone, one real event
        self.assertEqual(evs[0]["kind"], "event")
        self.assertIn(fid, evs[0]["description"])            # traceable from the invite
        keys = {(r["key_type"], r["key_value"]) for r in rows("SELECT * FROM flow_keys WHERE flow_id=?", fid)}
        self.assertIn(("calendar_event", res["ev"]), keys)
        self.assertIn(("invite_uid", res["invite_uid"]), keys)    # a reply to the invite resolves by UID
        st = {r["status"] for r in rows("SELECT status FROM calendar_holds WHERE flow_id=?", fid)}
        self.assertEqual(st, {"converted", "released"})
        brief = json.loads(rows("SELECT prep_brief_json FROM bookings WHERE flow_id=?", fid)[0]["prep_brief_json"])
        self.assertEqual(brief["call_start"], res["start"])
        self.assertTrue(brief["evidence"] and brief["questions"] and brief["thread_summary"])
        self.assertEqual(rows("SELECT status, chosen_n FROM slot_offers")[0], {"status": "chosen", "chosen_n": 2})

    def test_confirm_is_idempotent(self):
        fid = self.make_flow()
        booking.offer(fid, "Europe/London", "sig")
        first = booking.confirm(fid, 1)
        again = booking.confirm(fid, 1)
        self.assertEqual(again["status"], "already_booked")
        self.assertEqual(again["ev"], first["ev"])
        self.assertEqual(len(rows("SELECT * FROM bookings")), 1)

    def test_slot_taken_between_offer_and_confirm(self):
        fid = self.make_flow()
        got = booking.offer(fid, "Europe/London", "sig")
        s = utc(got[0]["start"])
        self.cal.add_event(s + timedelta(minutes=50), s + timedelta(minutes=80), "Investor call")
        res = booking.confirm(fid, 1)
        self.assertEqual(res["status"], "taken")
        self.assertIn("buffer", res["problems"])
        self.assertEqual(rows("SELECT * FROM bookings"), [])
        self.assertEqual([e for e in self.cal.events.values() if e["kind"] == "hold"], [])
        fresh = booking.offer(fid, "Europe/London", "sig")       # one reschedule round with fresh slots
        self.assertTrue(fresh)
        self.assertNotIn(got[0]["start"], [x["start"] for x in fresh])

    def test_calendar_unreadable_at_confirm_fails_closed(self):
        fid = self.make_flow()
        booking.offer(fid, "Europe/London", "sig")
        self.cal.fail("busy")
        self.assertEqual(booking.confirm(fid, 1)["status"], "error")
        self.assertEqual(rows("SELECT * FROM bookings"), [])

    def test_create_failure_undoes_the_claim(self):
        fid = self.make_flow()
        booking.offer(fid, "Europe/London", "sig")
        self.cal.fail("create_event")
        self.assertEqual(booking.confirm(fid, 1)["status"], "error")
        self.assertEqual(rows("SELECT * FROM bookings"), [])
        self.assertEqual(len(rows("SELECT * FROM calendar_holds WHERE status='held'")), 3)
        self.assertEqual(booking.confirm(fid, 1)["status"], "booked")     # works once the calendar is back

    def test_never_double_book(self):
        a, b = self.make_flow("Acme"), self.make_flow("Bolt")
        sa = booking.offer(a, "Europe/London", "sig")
        self.assertEqual(booking.confirm(a, 1)["status"], "booked")
        # forge an offer for B at the same time (as if a race slipped past the holds)
        with db.connect() as c:
            c.execute("INSERT INTO slot_offers(flow_id, slots_json, lead_tz, status, expires_at, created_at) "
                      "VALUES (?,?,?,?,?,?)", (b, json.dumps([{"n": 1, "start": sa[0]["start"], "end": sa[0]["end"]}]),
                                              "Europe/London", "open", "2099-01-01T00:00:00Z", clock.now_iso()))
        self.cal.events = {k: v for k, v in self.cal.events.items() if v["kind"] != "event"}   # calendar lost it
        res = booking.confirm(b, 1)
        self.assertEqual(res["status"], "taken")
        self.assertEqual(len(rows("SELECT * FROM bookings WHERE status='booked'")), 1)

    def test_times_in_offer_email_match(self):
        fid = self.make_flow()
        got = booking.offer(fid, "Asia/Dubai", "hq")
        body = "Thanks!\n{{SLOTS}}\nReply with the number that works.".replace(
            "{{SLOTS}}", slots.render(got, "Asia/Dubai"))
        self.assertEqual(slots.check_times_in_text(body, got, "Asia/Dubai"), [])


class ProviderChoiceTests(Base):
    def test_fake_when_configured_demo_or_dummy(self):
        self.assertIsInstance(cal.get_provider(), cal.FakeCalendar)
        fc.CALENDAR_PROVIDER = "google"
        config.DEMO = False
        self.assertIsInstance(cal.get_provider(), google.GoogleCalendar)
        config.DEMO = True
        self.assertIsInstance(cal.get_provider(), cal.FakeCalendar)
        config.DEMO = False
        with mock.patch("leadengine.dataset.is_dummy", return_value=True):
            self.assertIsInstance(cal.get_provider(), cal.FakeCalendar)


FAKE_ACCESS = "ya29.access-token-value"


class GoogleTests(Base):
    def setUp(self):
        super().setUp()
        self.gtmp = Path(tempfile.mkdtemp())
        self.saved_s = {n: getattr(settings, n) for n in ("GMAIL_CLIENT_SECRET_FILE", "GMAIL_TOKEN_FILE")}
        self.saved_transport = fetch.transport
        self.requests: list[httpx.Request] = []
        self.handler = lambda req: httpx.Response(500)

        def handle(req):
            self.requests.append(req)
            if req.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": FAKE_ACCESS, "expires_in": 3599})
            return self.handler(req)
        fetch.transport = lambda: httpx.MockTransport(handle)
        settings.GMAIL_CLIENT_SECRET_FILE = self.gtmp / "client_secret.json"
        settings.GMAIL_TOKEN_FILE = self.gtmp / "token.json"
        settings.GMAIL_CLIENT_SECRET_FILE.write_text(json.dumps({"installed": {
            "client_id": "cid", "client_secret": "sec", "token_uri": "https://oauth2.googleapis.com/token"}}))
        gmail._reset_cache()
        self.res = mock.patch("leadengine.flow.resilience.call", lambda service, fn, *a, **k: fn(*a, **k))
        self.res.start()

    def tearDown(self):
        self.res.stop()
        for n, v in self.saved_s.items():
            setattr(settings, n, v)
        fetch.transport = self.saved_transport
        gmail._reset_cache()
        shutil.rmtree(self.gtmp, ignore_errors=True)
        super().tearDown()

    def token(self, scopes):
        settings.GMAIL_TOKEN_FILE.write_text(json.dumps({"refresh_token": "1//r", "email": "me@x.com",
                                                         "scopes": scopes}))

    def test_old_token_without_calendar_scope_fails_closed_without_network(self):
        self.token(["https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/gmail.readonly"])
        g = google.GoogleCalendar()
        with self.assertRaises(CalendarNotConnected) as cm:
            g.busy(clock.now(), clock.now() + timedelta(days=3))
        self.assertIn(NOT_CONNECTED, str(cm.exception))
        self.assertEqual(self.requests, [])
        ok, why = g.ready()
        self.assertFalse(ok)
        self.assertIn("gmail-auth", why)
        self.assertTrue(gmail.GmailSender().ready()[0])     # Gmail sending still works with the old token
        fid = self.make_flow()
        self.assertIsNone(booking.offer(fid, "Europe/London", "sig", provider=g))   # booking fails closed

    def test_authorized_scopes_and_new_scopes(self):
        self.assertIn("https://www.googleapis.com/auth/calendar.events", gmail.SCOPES)
        self.assertIn("https://www.googleapis.com/auth/calendar.freebusy", gmail.SCOPES)
        self.token("a b")
        self.assertEqual(gmail.authorized_scopes(), ["a", "b"])
        settings.GMAIL_TOKEN_FILE.unlink()
        self.assertEqual(gmail.authorized_scopes(), [])

    def test_busy_reads_freebusy_and_events(self):
        self.token(gmail.SCOPES)

        def handler(req):
            self.assertEqual(req.headers["authorization"], f"Bearer {FAKE_ACCESS}")
            if req.url.path.endswith("/freeBusy"):
                return httpx.Response(200, json={"calendars": {"primary": {"busy": [
                    {"start": "2027-01-05T09:00:00Z", "end": "2027-01-05T10:00:00Z"}]}}})
            if req.url.path.endswith("/events"):
                return httpx.Response(200, json={"items": [
                    {"id": "e1", "summary": "Board meeting", "start": {"dateTime": "2027-01-05T09:00:00Z"},
                     "end": {"dateTime": "2027-01-05T10:00:00Z"}, "attendees": [{"email": "cfo@x.com"}]},
                    {"id": "e2", "summary": "Offsite", "start": {"date": "2027-01-06"}, "end": {"date": "2027-01-07"}},
                    {"id": "e3", "summary": "Birthday", "transparency": "transparent",
                     "start": {"date": "2027-01-07"}, "end": {"date": "2027-01-08"}},
                    {"id": "e4", "summary": "OOO", "eventType": "outOfOffice",
                     "start": {"dateTime": "2027-01-08T00:00:00Z"}, "end": {"dateTime": "2027-01-09T00:00:00Z"}},
                    {"id": "e5", "summary": "Maybe", "status": "tentative",
                     "start": {"dateTime": "2027-01-11T09:00:00Z"}, "end": {"dateTime": "2027-01-11T09:30:00Z"}},
                    {"id": "e6", "summary": "HOLD: call with Bolt", "extendedProperties": {"private": {"leadengine_hold": "1"}},
                     "start": {"dateTime": "2027-01-12T09:00:00Z"}, "end": {"dateTime": "2027-01-12T09:20:00Z"}}]})
            return httpx.Response(404)
        self.handler = handler
        busy = google.GoogleCalendar().busy(clock.now(), clock.now() + timedelta(days=10))
        kinds = {b["id"]: b["kind"] for b in busy if b["id"]}
        self.assertEqual(kinds, {"e1": "event", "e2": "all_day", "e4": "ooo", "e5": "tentative", "e6": "hold"})
        self.assertIn("cfo@x.com", [a for b in busy for a in b["attendees"]])
        self.assertTrue(any(b["kind"] == "busy" for b in busy))
        allday = next(b for b in busy if b["id"] == "e2")
        self.assertEqual(local(allday["start"]).hour, 0)          # all day in my zone

    def test_create_event_has_meet_link_and_notifies(self):
        self.token(gmail.SCOPES)
        seen = {}

        def handler(req):
            seen["params"] = dict(req.url.params)
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"id": seen["body"]["id"], "hangoutLink": "https://meet.google.com/abc",
                                             "iCalUID": "uid@google.com"})
        self.handler = handler
        s = ist(2027, 1, 5, 16, 0)
        ev = google.GoogleCalendar().create_event(s, s + timedelta(minutes=20), "Sprinto call", "lead@x.com", "Ref: fl_1",
                                                  event_key="fl_1:2027")
        self.assertEqual(ev, {"id": seen["body"]["id"], "link": "https://meet.google.com/abc", "invite_uid": "uid@google.com"})
        self.assertEqual(seen["params"]["sendUpdates"], "all")
        self.assertEqual(seen["params"]["conferenceDataVersion"], "1")
        self.assertEqual(seen["body"]["conferenceData"]["createRequest"]["conferenceSolutionKey"]["type"], "hangoutsMeet")
        self.assertRegex(seen["body"]["id"], r"^[a-v0-9]{5,}$")
        self.assertEqual(google._event_id("fl_1:2027"), seen["body"]["id"])   # deterministic: retries can't duplicate

    def test_http_error_raises_so_callers_fail_closed(self):
        self.token(gmail.SCOPES)
        self.handler = lambda req: httpx.Response(503, json={"error": {"message": "backend"}})
        with self.assertRaises(Exception):
            google.GoogleCalendar().busy(clock.now(), clock.now() + timedelta(days=1))
        fid = self.make_flow()
        self.assertIsNone(booking.offer(fid, "Europe/London", "sig", provider=google.GoogleCalendar()))


if __name__ == "__main__":
    import unittest
    unittest.main()
