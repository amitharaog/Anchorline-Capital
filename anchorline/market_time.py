"""Market clock helpers: Eastern time, trading days, holding-period deadlines."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import broker, db

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")


def now_et() -> datetime:
    return datetime.now(ET)


def hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def trading_days(start: date, end: date) -> list[str]:
    """Trading days (YYYY-MM-DD) between start and end inclusive, cached in kv."""
    key = f"calendar:{start.isoformat()}:{end.isoformat()}"
    cached = db.kv_get(key)
    if cached is not None:
        return cached
    days = [d["date"] for d in broker.calendar(start.isoformat(), end.isoformat())]
    db.kv_set(key, days)
    return days


def _window(around: date) -> list[str]:
    return trading_days(around - timedelta(days=20), around + timedelta(days=20))


def is_trading_day(d: date) -> bool:
    return d.isoformat() in _window(d)


def add_trading_days(day: str, n: int) -> str:
    """The trading day `n` trading days after `day` (n=0 returns `day`)."""
    d = date.fromisoformat(day)
    days = _window(d)
    if day not in days:
        days = sorted(set(days) | {day})
    i = days.index(day) + n
    return days[min(max(i, 0), len(days) - 1)]


def previous_trading_day(day: str) -> str:
    return add_trading_days(day, -1)


def today_et() -> str:
    return now_et().date().isoformat()


def ist(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %H:%M IST")
