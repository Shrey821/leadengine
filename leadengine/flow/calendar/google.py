"""Google Calendar adapter on the same OAuth login as Gmail (calendar.events + calendar.freebusy scopes).

- busy(): freeBusy for every calendar in CALENDARS_TO_CHECK, plus events.list for titles, attendees,
  tentative / all-day / out-of-office entries (the privacy validator needs the titles and attendees).
- create_event(): conferenceData (Meet link), sendUpdates=all, a deterministic event id so a retried
  create can never make a second event.
- Every HTTP call goes through flow.resilience.call("calendar", fn): an outage opens the breaker instead
  of retrying. A token without the calendar scopes fails closed before any network call."""
from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import httpx

from .. import config as fconfig
from .base import CalendarError, CalendarNotConnected, CalendarProvider, iso, utc

API = "https://www.googleapis.com/calendar/v3"
REQUIRED_SCOPES = ("https://www.googleapis.com/auth/calendar.events",
                   "https://www.googleapis.com/auth/calendar.freebusy")
HOLD_MARK = "leadengine_hold"


def _resilient(fn):
    try:
        from .. import resilience
    except ImportError:      # resilience layer not installed yet: call directly (still raises on error)
        return fn()
    return resilience.call("calendar", fn)


def _raise_for(resp: httpx.Response, what: str) -> None:
    if resp.status_code < 400:
        return
    from ...outreach.senders import gmail
    detail = gmail._google_error(resp)
    if resp.status_code in (401, 403) and "scope" in detail.lower():
        raise CalendarNotConnected()
    err = httpx.HTTPStatusError(f"Calendar {what} failed: {detail}", request=resp.request, response=resp)
    raise err


def _event_id(key: str) -> str:
    """Google event ids use base32hex (a-v, 0-9), 5-1024 chars."""
    raw = hashlib.sha256(key.encode()).digest()[:20]
    return base64.b32hexencode(raw).decode().lower().rstrip("=")


class GoogleCalendar(CalendarProvider):
    name = "google"
    real = True

    def __init__(self, calendars: list[str] | None = None, my_tz: str | None = None):
        self.calendars = list(calendars or fconfig.CALENDARS_TO_CHECK or ["primary"])
        self.primary = self.calendars[0]
        self.my_tz = my_tz or fconfig.MY_TZ

    # --- auth ------------------------------------------------------------------------------------
    def ready(self) -> tuple[bool, str]:
        from ...outreach.senders import gmail
        ok, why = gmail.GmailSender().ready()
        if not ok:
            return False, why
        have = set(gmail.authorized_scopes())
        if not all(s in have for s in REQUIRED_SCOPES):
            return False, CalendarNotConnected().args[0]
        return True, ""

    def _token(self, c: httpx.Client) -> str:
        from ...outreach.senders import gmail
        from ...outreach.senders.base import SendError
        ok, why = self.ready()
        if not ok:
            raise CalendarNotConnected(why if "Calendar" in why else CalendarNotConnected().args[0])
        try:
            return gmail.GmailSender()._access_token(c)
        except SendError as e:
            raise CalendarNotConnected(f"{CalendarNotConnected().args[0]} ({e})") from None

    def _request(self, method: str, path: str, what: str, **kw) -> dict | None:
        from ...outreach.senders import gmail
        self.ready_or_raise()

        def go():
            with gmail._client() as c:
                headers = {"Authorization": f"Bearer {self._token(c)}"}
                resp = c.request(method, f"{API}{path}", headers=headers, **kw)
                if method == "GET" and resp.status_code in (404, 410) and what == "get_event":
                    return None
                if method == "DELETE" and resp.status_code in (404, 410):
                    return None            # already gone
                if what == "create_event" and resp.status_code == 409:
                    return {"_conflict": True}
                _raise_for(resp, what)
                return resp.json() if resp.content else {}
        return _resilient(go)

    def ready_or_raise(self) -> None:
        ok, why = self.ready()
        if not ok:
            raise CalendarNotConnected(why if why.startswith("Calendar") else f"{CalendarNotConnected().args[0]} ({why})")

    # --- reading ---------------------------------------------------------------------------------
    def busy(self, start, end, calendars=None) -> list[dict]:
        cals = list(calendars or self.calendars)
        s, e = iso(start), iso(end)
        fb = self._request("POST", "/freeBusy", "freebusy",
                           json={"timeMin": s, "timeMax": e, "items": [{"id": c} for c in cals]}) or {}
        out: list[dict] = []
        for cal, data in (fb.get("calendars") or {}).items():
            if data.get("errors"):
                raise CalendarError(f"Calendar {cal} could not be read: {data['errors'][0].get('reason', 'error')}")
            for p in data.get("busy") or []:
                out.append({"id": None, "start": utc(p["start"]), "end": utc(p["end"]), "title": "",
                            "attendees": [], "kind": "busy"})
        for cal in cals:
            page = None
            while True:
                params = {"timeMin": s, "timeMax": e, "singleEvents": "true", "orderBy": "startTime",
                          "maxResults": 250, "showDeleted": "false"}
                if page:
                    params["pageToken"] = page
                data = self._request("GET", f"/calendars/{cal}/events", "events.list", params=params) or {}
                for ev in data.get("items") or []:
                    b = self._to_busy(ev)
                    if b:
                        out.append(b)
                page = data.get("nextPageToken")
                if not page:
                    break
        out.sort(key=lambda b: (b["start"], b["end"]))
        return out

    def _bound(self, part: dict, end: bool = False) -> datetime:
        if part.get("dateTime"):
            return utc(part["dateTime"])
        d = date.fromisoformat(part["date"])
        return datetime.combine(d, time(0), ZoneInfo(part.get("timeZone") or self.my_tz)).astimezone(ZoneInfo("UTC"))

    def _to_busy(self, ev: dict) -> dict | None:
        if ev.get("status") == "cancelled":
            return None
        me_declined = any(a.get("self") and a.get("responseStatus") == "declined" for a in ev.get("attendees") or [])
        if me_declined:
            return None
        priv = ((ev.get("extendedProperties") or {}).get("private") or {})
        all_day = "date" in (ev.get("start") or {})
        if ev.get("eventType") == "outOfOffice":
            kind = "ooo"
        elif priv.get(HOLD_MARK):
            kind = "hold"
        elif ev.get("status") == "tentative" or any(
                a.get("self") and a.get("responseStatus") in ("tentative", "needsAction") for a in ev.get("attendees") or []):
            kind = "tentative"
        elif all_day:
            kind = "all_day"
        else:
            kind = "event"
        if ev.get("transparency") == "transparent" and kind not in ("ooo", "tentative", "hold"):
            if all_day or kind == "event":
                return None            # marked "free" (birthdays, reminders): not busy
        return {"id": ev.get("id"), "start": self._bound(ev["start"]), "end": self._bound(ev["end"], True),
                "title": ev.get("summary") or "", "kind": kind,
                "attendees": [a.get("email", "") for a in ev.get("attendees") or [] if not a.get("self")]}

    def get_event(self, event_id):
        ev = self._request("GET", f"/calendars/{self.primary}/events/{event_id}", "get_event")
        if not ev or ev.get("status") == "cancelled":
            return None
        return {"id": ev["id"], "start": self._bound(ev["start"]), "end": self._bound(ev["end"], True),
                "title": ev.get("summary") or "", "attendees": [a.get("email", "") for a in ev.get("attendees") or []],
                "link": ev.get("hangoutLink"), "invite_uid": ev.get("iCalUID")}

    # --- writing ---------------------------------------------------------------------------------
    def create_event(self, start, end, title, attendee, description, *, event_key=None) -> dict:
        eid = _event_id(event_key) if event_key else None
        body = {"summary": title, "description": description,
                "start": {"dateTime": iso(start)}, "end": {"dateTime": iso(end)},
                "attendees": [{"email": attendee}] if attendee else [],
                "conferenceData": {"createRequest": {"requestId": event_key or uuid.uuid4().hex,
                                                     "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
                "reminders": {"useDefault": True}}
        if eid:
            body["id"] = eid
        ev = self._request("POST", f"/calendars/{self.primary}/events", "create_event", json=body,
                           params={"conferenceDataVersion": 1, "sendUpdates": "all"})
        if ev and ev.get("_conflict") and eid:     # created by an earlier attempt: reuse it
            got = self.get_event(eid)
            if not got:
                raise CalendarError("event id conflict but the event cannot be read")
            return {"id": got["id"], "link": got["link"], "invite_uid": got["invite_uid"]}
        if not ev or not ev.get("id"):
            raise CalendarError("calendar did not return the created event")
        return {"id": ev["id"], "link": ev.get("hangoutLink"), "invite_uid": ev.get("iCalUID")}

    def patch_event(self, event_id, start, end) -> dict:
        ev = self._request("PATCH", f"/calendars/{self.primary}/events/{event_id}", "patch_event",
                           json={"start": {"dateTime": iso(start)}, "end": {"dateTime": iso(end)}},
                           params={"sendUpdates": "all", "conferenceDataVersion": 1}) or {}
        return {"id": ev.get("id", event_id), "link": ev.get("hangoutLink"), "invite_uid": ev.get("iCalUID")}

    def delete_event(self, event_id) -> None:
        self._request("DELETE", f"/calendars/{self.primary}/events/{event_id}", "delete_event",
                      params={"sendUpdates": "all"})

    def create_hold(self, start, end, title) -> str:
        ev = self._request("POST", f"/calendars/{self.primary}/events", "create_hold", json={
            "summary": title, "status": "tentative", "transparency": "opaque",
            "start": {"dateTime": iso(start)}, "end": {"dateTime": iso(end)},
            "extendedProperties": {"private": {HOLD_MARK: "1"}}}, params={"sendUpdates": "none"})
        if not ev or not ev.get("id"):
            raise CalendarError("calendar did not return the hold")
        return ev["id"]

    def delete_hold(self, hold_id) -> None:
        self._request("DELETE", f"/calendars/{self.primary}/events/{hold_id}", "delete_hold",
                      params={"sendUpdates": "none"})
