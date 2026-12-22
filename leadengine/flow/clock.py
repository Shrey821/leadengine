"""The one clock every phase 4-5 module reads. `set_fake()` freezes it for the demo and tests;
`advance()` fast-forwards it. Business-day and send-window maths live here too.

Stored times are UTC ISO strings 'YYYY-MM-DDTHH:MM:SSZ'."""
from __future__ import annotations

import random
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_fake: datetime | None = None


def now() -> datetime:
    if _fake is not None:
        return _fake
    return datetime.now(timezone.utc).replace(microsecond=0)   # the only real-clock read in phase 4-5


def now_iso() -> str:
    return iso(now())


def set_fake(dt: datetime | str | None) -> None:
    global _fake
    if dt is None:
        _fake = None
        return
    if isinstance(dt, str):
        dt = parse(dt)
    _fake = _utc(dt)


def is_fake() -> bool:
    return _fake is not None


def advance(**kw) -> datetime:
    """Move the fake clock forward (starts faking from the real time if it was not fake yet)."""
    global _fake
    _fake = now() + timedelta(**kw)
    return _fake


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _utc(value)
    s = str(value).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    if len(s) == 10:                       # a bare date: midnight UTC
        s += "T00:00:00+00:00"
    return _utc(datetime.fromisoformat(s))


def zone(tz: str | None):
    """ZoneInfo for a name; falls back to MY_TZ, then UTC. Never raises."""
    if tz:
        try:
            return ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    try:
        from . import config
        return ZoneInfo(config.MY_TZ)
    except Exception:
        return timezone.utc


def _holiday_set(holidays) -> set[date]:
    out = set()
    for h in holidays or ():
        if isinstance(h, datetime):
            out.add(h.date())
        elif isinstance(h, date):
            out.add(h)
        elif h:
            try:
                out.add(date.fromisoformat(str(h)[:10]))
            except ValueError:
                pass
    return out


def is_business_day(d: date | datetime, holidays=()) -> bool:
    if isinstance(d, datetime):
        d = d.date()
    return d.weekday() < 5 and d not in _holiday_set(holidays)


def add_business_days(dt: datetime, n: int, tz: str | None = None, holidays=()) -> datetime:
    """dt plus n business days in the zone `tz` (same local time of day), returned in UTC.
    Weekends and holidays are skipped. n=0 rolls a non-business day forward to the next business day."""
    z = zone(tz)
    hol = _holiday_set(holidays)
    local = _utc(dt).astimezone(z)
    d = local.date()
    if n <= 0:
        while not is_business_day(d, hol):
            d += timedelta(days=1)
    else:
        left = n
        while left > 0:
            d += timedelta(days=1)
            if is_business_day(d, hol):
                left -= 1
    out = datetime.combine(d, local.time().replace(tzinfo=None), tzinfo=z)
    return _utc(out)


def _window(window: str) -> tuple[dtime, dtime]:
    try:
        a, b = window.split("-")
        ha, ma = (int(x) for x in a.strip().split(":"))
        hb, mb = (int(x) for x in b.strip().split(":"))
        return dtime(ha, ma), dtime(hb, mb)
    except Exception:
        return dtime(9, 30), dtime(16, 30)


def next_send_time(after: datetime, tz: str | None, window: str = "09:30-16:30", jitter_min: int = 0,
                   seed=None, holidays=()) -> datetime:
    """The earliest moment >= `after` that is inside the send window on a business day in the lead's zone,
    plus a jitter of 0..jitter_min minutes (deterministic when `seed` is given). Never leaves the window."""
    z = zone(tz)
    hol = _holiday_set(holidays)
    start_t, end_t = _window(window)
    jitter = 0
    if jitter_min and jitter_min > 0:
        rng = random.Random(seed) if seed is not None else random.Random()
        jitter = rng.randint(0, int(jitter_min))
    local = _utc(after).astimezone(z)
    d = local.date()
    for _ in range(400):
        w_start = datetime.combine(d, start_t, tzinfo=z)
        w_end = datetime.combine(d, end_t, tzinfo=z)
        if is_business_day(d, hol):
            cand = max(local, w_start) + timedelta(minutes=jitter)
            if cand <= w_end:
                return _utc(cand)
            cand = max(local, w_start)            # jitter would leave the window: send without it
            if cand <= w_end:
                return _utc(min(cand + timedelta(minutes=jitter), w_end))
        d += timedelta(days=1)
        local = datetime.combine(d, dtime(0, 0), tzinfo=z)
    return _utc(after)


def in_send_window(at: datetime, tz: str | None, window: str = "09:30-16:30", holidays=()) -> bool:
    z = zone(tz)
    local = _utc(at).astimezone(z)
    start_t, end_t = _window(window)
    return is_business_day(local.date(), holidays) and start_t <= local.time().replace(tzinfo=None) <= end_t
