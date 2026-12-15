from datetime import date
from unittest.mock import patch

import pytest

from research_system import market_data
from research_system.market_data import trading_calendar
from research_system.strategies import trading_calendar as strategy_calendar


def test_strategy_dates_use_the_market_calendar() -> None:
    assert market_data.DEFAULT_CALENDAR_ID == strategy_calendar.DEFAULT_CALENDAR_ID
    assert market_data.trading_dates is strategy_calendar.trading_dates
    assert market_data.is_trading_day is strategy_calendar.is_trading_day
    assert strategy_calendar.trading_dates(date(2026, 1, 2), date(2026, 1, 1)) == []


def test_unavailable_calendar_preserves_weekday_policy_and_reports_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    friday = date(2026, 11, 13)
    monday = date(2026, 11, 16)
    with patch.object(
        trading_calendar, "_calendar", side_effect=ImportError("private")
    ):
        assert strategy_calendar.is_trading_day(friday)
        assert market_data.trading_dates(friday, monday) == [friday, monday]
        assert strategy_calendar.next_trading_day(friday) == monday
    assert "calendar.is_session failed type=ImportError" in caplog.text
    assert "calendar.sessions_in_range failed type=ImportError" in caplog.text
    assert "private" not in caplog.text
