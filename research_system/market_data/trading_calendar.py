from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING

from research_system.common.failures import record_runtime_failure

if TYPE_CHECKING:
    from exchange_calendars import ExchangeCalendar

DEFAULT_CALENDAR_ID = "XSHG"


@lru_cache(maxsize=8)
def _calendar(calendar_id: str) -> ExchangeCalendar:
    import exchange_calendars as xcals

    return xcals.get_calendar(calendar_id)


def is_trading_day(value: date, *, calendar_id: str = DEFAULT_CALENDAR_ID) -> bool:
    """Return whether *value* is an exchange session.

    The weekday fallback keeps local development usable when the optional calendar
    package is unavailable, while production dependencies pin exchange-calendars.
    """

    if value.weekday() >= 5:
        return False
    try:
        import pandas as pd

        active = bool(_calendar(calendar_id).is_session(pd.Timestamp(value)))
    except (ImportError, KeyError, ValueError) as exc:
        # Keep the weekday policy when the installed exchange calendar is unavailable.
        record_runtime_failure("calendar.is_session", exc)
        return value.weekday() < 5
    return active


def trading_dates(
    start: date,
    end: date,
    *,
    calendar_id: str = DEFAULT_CALENDAR_ID,
) -> list[date]:
    if end < start:
        return []
    try:
        import pandas as pd

        sessions = _calendar(calendar_id).sessions_in_range(
            pd.Timestamp(start), pd.Timestamp(end)
        )
        dates = [value.date() for value in sessions]
    except (ImportError, KeyError, ValueError) as exc:
        # Historical reports use weekdays outside the calendar coverage window.
        record_runtime_failure("calendar.sessions_in_range", exc)
        values: list[date] = []
        cursor = start
        while cursor <= end:
            if cursor.weekday() < 5:
                values.append(cursor)
            cursor += timedelta(days=1)
        return values
    return dates
