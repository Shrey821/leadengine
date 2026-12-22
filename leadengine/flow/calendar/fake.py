"""In-memory calendar for the demo, the tests and any dummy database. Never touches the network.

Failure injection: `fail("busy")` makes the next busy() raise (pass times=-1 for every call),
`fail("*")` fails every method; `heal()` clears it."""
from __future__ import annotations

import hashlib
import itertools
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .base import CalendarError, CalendarProvider, utc


class FakeCalendar(CalendarProvider):
    name = "fake"
    real = False

    def __init__(self):
        self.events: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._fail: dict[str, int] = {}
        self.calls: list[tuple] = []      # (method, args) for assertions

    # --- fixtures ---------------------------------------------------------------------------
    def add_event(self, start, end, title="Meeting", attendees=(), kind="event", calendar="primary") -> str:
        eid = f"fev_{next(self._ids)}"
        self.events[eid] = {"id": eid, "start": utc(start), "end": utc(end), "title": title,
                            "attendees": list(attendees), "kind": kind, "calendar": calendar,
                            "link": None, "invite_uid": None}
        return eid

    def add_all_day(self, day: date, tz: str = "Asia/Kolkata", title="All day", kind="all_day", days=1) -> str:
        z = ZoneInfo(tz)
        start = datetime.combine(day, time(0), z)
        return self.add_event(start, datetime.combine(day + timedelta(days=days), time(0), z), title, kind=kind)

    def add_ooo(self, start, end, title="Out of office") -> str:
        return self.add_event(start, end, title, kind="ooo")

    def move_by_hand(self, event_id: str, start, end) -> None:
        """What Shreyansh does in Google Calendar: no invite logic, just a new time."""
        self.events[event_id]["start"], self.events[event_id]["end"] = utc(start), utc(end)

    def fail(self, method: str = "*", times: int = 1) -> None:
        self._fail[method] = times

    def heal(self) -> None:
        self._fail.clear()

    def reset(self) -> None:
        self.events.clear()
        self._fail.clear()
        self.calls.clear()

    def _check(self, method: str, *args) -> None:
        self.calls.append((method, args))
        for key in (method, "*"):
            n = self._fail.get(key)
            if n:
                if n > 0:
                    self._fail[key] = n - 1
                raise CalendarError(f"fake calendar failure in {method}", status=503)

    # --- provider API ------------------------------------------------------------------------
    def busy(self, start, end, calendars=None) -> list[dict]:
        self._check("busy", start, end)
        s, e = utc(start), utc(end)
        cals = set(calendars or ["primary"])
        out = []
        for ev in sorted(self.events.values(), key=lambda x: (x["start"], x["id"])):
            if ev["calendar"] not in cals and "primary" not in cals:
                continue
            if ev["start"] < e and ev["end"] > s:
                out.append({k: ev[k] for k in ("id", "start", "end", "title", "attendees", "kind")})
        return out

    def get_event(self, event_id):
        self._check("get_event", event_id)
        ev = self.events.get(event_id)
        return dict(ev) if ev else None

    def create_event(self, start, end, title, attendee, description, *, event_key=None) -> dict:
        self._check("create_event", start, end, title)
        if event_key:
            for ev in self.events.values():
                if ev.get("event_key") == event_key:
                    return {"id": ev["id"], "link": ev["link"], "invite_uid": ev["invite_uid"]}
        eid = self.add_event(start, end, title, attendees=[attendee] if attendee else [], kind="event")
        h = hashlib.sha1(eid.encode()).hexdigest()[:10]
        self.events[eid].update({"link": f"https://meet.example/{h}", "invite_uid": f"{eid}@fake.calendar",
                                 "description": description, "event_key": event_key})
        return {"id": eid, "link": self.events[eid]["link"], "invite_uid": self.events[eid]["invite_uid"]}

    def patch_event(self, event_id, start, end) -> dict:
        self._check("patch_event", event_id, start, end)
        ev = self.events.get(event_id)
        if not ev:
            raise CalendarError("event not found", status=404)
        ev["start"], ev["end"] = utc(start), utc(end)
        return {"id": event_id, "link": ev["link"], "invite_uid": ev["invite_uid"]}

    def delete_event(self, event_id) -> None:
        self._check("delete_event", event_id)
        self.events.pop(event_id, None)

    def create_hold(self, start, end, title) -> str:
        self._check("create_hold", start, end, title)
        return self.add_event(start, end, title, kind="hold")

    def delete_hold(self, hold_id) -> None:
        self._check("delete_hold", hold_id)
        self.events.pop(hold_id, None)
