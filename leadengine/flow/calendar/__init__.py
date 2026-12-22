"""Calendar adapters. `get_provider()` picks the fake calendar for the demo, tests and dummy data."""
from __future__ import annotations

from .base import NOT_CONNECTED, CalendarError, CalendarNotConnected, CalendarProvider  # noqa: F401
from .fake import FakeCalendar

_fake: FakeCalendar | None = None


def fake() -> FakeCalendar:
    """The process-wide fake calendar (holds and events persist between calls, like a real one)."""
    global _fake
    if _fake is None:
        _fake = FakeCalendar()
    return _fake


def reset_fake() -> FakeCalendar:
    global _fake
    _fake = FakeCalendar()
    return _fake


def use_fake() -> bool:
    from ... import config as main_config
    from .. import config as flow_config
    if (getattr(flow_config, "CALENDAR_PROVIDER", "google") or "").lower() == "fake":
        return True
    if getattr(main_config, "DEMO", False):
        return True
    try:
        from ... import dataset
        return dataset.is_dummy()
    except Exception:        # unreadable DB: stay on the safe side, never touch a real calendar
        return True


def demo_real_calendar() -> bool:
    """Use the redirecting Google Calendar (invite only DEMO_REDIRECT_TO, "[Demo]" titles) when a valid
    DEMO_REDIRECT_TO is set and either
    - the open database is data/dummy.db and DEMO_REAL_CALENDAR=yes (D99), or
    - the open database is the real data/leads.db: while email is redirected, a booking must not invite the
      real prospect either (D101).
    Never for the offline demo or temporary databases (they get the fake calendar)."""
    from ... import config as main_config
    from ...outreach import settings as osettings
    from .. import config as flow_config
    if getattr(main_config, "DEMO", False):
        return False
    if (getattr(flow_config, "CALENDAR_PROVIDER", "google") or "").lower() == "fake":
        return False
    to = (osettings.DEMO_REDIRECT_TO or "").strip()
    if "@" not in to or " " in to:
        return False
    try:
        from ... import dataset
        db_path = main_config.DB_PATH.resolve()
        if db_path == dataset.REAL_DB.resolve():
            return True
        return bool(getattr(flow_config, "DEMO_REAL_CALENDAR", False)) and db_path == dataset.DUMMY_DB.resolve() \
            and dataset.is_dummy()
    except Exception:
        return False


def get_provider() -> CalendarProvider:
    if demo_real_calendar():
        from .demo import DemoGoogleCalendar
        return DemoGoogleCalendar()
    if use_fake():
        return fake()
    from .google import GoogleCalendar
    return GoogleCalendar()
