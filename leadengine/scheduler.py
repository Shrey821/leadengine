"""Trigger: daily cron at 8 AM on weekdays (local time)."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

from . import config, pipeline


def next_run(after: datetime | None = None) -> datetime:
    now = after or datetime.now()
    t = now.replace(hour=config.SCHEDULE_HOUR, minute=config.SCHEDULE_MINUTE, second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    while t.weekday() not in config.SCHEDULE_WEEKDAYS:
        t += timedelta(days=1)
    return t


def loop(stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    while not stop.is_set():
        target = next_run()
        print(f"[scheduler] next run {target:%a %d %b %H:%M}", flush=True)
        while not stop.is_set() and datetime.now() < target:
            # short sleeps so laptop sleep / clock changes don't make us miss the slot by hours
            stop.wait(min(60, max(1, (target - datetime.now()).total_seconds())))
        if stop.is_set():
            return
        pipeline.run_daily(trigger="schedule")
        time.sleep(61)  # never fire twice for the same minute


def start_background() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=loop, args=(stop,), daemon=True, name="scheduler").start()
    return stop
