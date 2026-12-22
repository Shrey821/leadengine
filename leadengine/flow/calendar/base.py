"""Calendar provider interface (section 7). Times in and out are tz-aware UTC datetimes.

A busy entry is {"id", "start", "end", "title", "attendees", "kind"} where kind is one of
event | tentative | all_day | ooo | hold | busy. Titles and attendees are returned only so the
privacy validator can make sure no email mentions them; they are never shown to a lead.
Every method raises on failure: callers fail closed (no slots, no booking)."""
from __future__ import annotations

from datetime import datetime, timezone

NOT_CONNECTED = "Calendar not connected: run `python -m leadengine gmail-auth` again to add calendar access"


class CalendarError(Exception):
    """The calendar could not be read or changed. `status` is the HTTP status when there was one."""

    def __init__(self, message: str = "calendar error", status: int | None = None):
        super().__init__(message)
        self.status = status
        self.status_code = status


class CalendarNotConnected(CalendarError):
    """No token, or the token lacks the calendar scopes: a person must re-authorize."""

    def __init__(self, message: str = NOT_CONNECTED):
        super().__init__(message, status=401)


def utc(dt: datetime | str) -> datetime:
    """Normalise an ISO string or datetime to a tz-aware UTC datetime."""
    if isinstance(dt, str):
        s = dt.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime | str) -> str:
    return utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


class CalendarProvider:
    name = "base"
    real = False

    def busy(self, start: datetime, end: datetime, calendars: list[str] | None = None) -> list[dict]:
        raise NotImplementedError

    def get_event(self, event_id: str) -> dict | None:
        """{"id","start","end","title","attendees","link","invite_uid"} or None when it no longer exists."""
        raise NotImplementedError

    def create_event(self, start: datetime, end: datetime, title: str, attendee: str, description: str,
                     *, event_key: str | None = None) -> dict:
        """Create the call with a video link and invite the attendee. Returns {"id","link","invite_uid"}.
        `event_key` makes the create idempotent (a retry finds the same event instead of a second one)."""
        raise NotImplementedError

    def patch_event(self, event_id: str, start: datetime, end: datetime) -> dict:
        """Move the SAME event (link kept, updated invite sent)."""
        raise NotImplementedError

    def delete_event(self, event_id: str) -> None:
        raise NotImplementedError

    def create_hold(self, start: datetime, end: datetime, title: str) -> str:
        raise NotImplementedError

    def delete_hold(self, hold_id: str) -> None:
        raise NotImplementedError
