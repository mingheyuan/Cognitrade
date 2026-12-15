from __future__ import annotations

from datetime import date, timedelta

from research_system.market_data.trading_calendar import (
    DEFAULT_CALENDAR_ID,
    is_trading_day,
    trading_dates,
)


def next_trading_day(value: date, *, calendar_id: str = DEFAULT_CALENDAR_ID) -> date:
    candidate = value + timedelta(days=1)
    while not is_trading_day(candidate, calendar_id=calendar_id):
        candidate += timedelta(days=1)
    return candidate


def add_trading_days(
    value: date,
    days: int,
    *,
    calendar_id: str = DEFAULT_CALENDAR_ID,
) -> date:
    candidate = value
    remaining = max(0, int(days))
    while remaining:
        candidate = next_trading_day(candidate, calendar_id=calendar_id)
        remaining -= 1
    return candidate


def trading_day_distance(
    start: date,
    end: date,
    *,
    calendar_id: str = DEFAULT_CALENDAR_ID,
) -> int:
    if end <= start:
        return 0
    return len(trading_dates(start + timedelta(days=1), end, calendar_id=calendar_id))


__all__ = [
    "DEFAULT_CALENDAR_ID",
    "add_trading_days",
    "is_trading_day",
    "next_trading_day",
    "trading_dates",
    "trading_day_distance",
]
