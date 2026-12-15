"""Stable request parsing and error fields at the market service boundary."""

from datetime import UTC, datetime

import pytest

from research_system.market_data import service, service_inputs
from research_system.market_data.service_inputs import (
    MarketDataServiceError,
    parse_asset_type,
    parse_market_scope,
    parse_market_timestamp,
)


def test_service_still_exports_error_and_parsers() -> None:
    assert service.MarketDataServiceError is MarketDataServiceError
    assert service.parse_market_date is service_inputs.parse_market_date
    assert service.parse_market_symbol is service_inputs.parse_market_symbol
    details = {"dimension": "2_kline"}
    error = MarketDataServiceError("invalid", "invalid request", details=details)
    details.clear()
    assert error.details == {"dimension": "2_kline"}
    assert str(error) == error.message == "invalid request"
    assert error.status_code == 400


@pytest.mark.parametrize(
    ("symbol", "market", "expected"),
    [
        ("600519.SH", "a_share", ("CN_EQUITY", "Asia/Shanghai")),
        ("160000", " FUND ", ("CN_FUND", "Asia/Shanghai")),
        ("AAPL.NASDAQ", "", ("US_EQUITY", "America/New_York")),
        ("00005.HK", "", ("HK_EQUITY", "Asia/Hong_Kong")),
        ("00005.HK", "us", ("US_EQUITY", "America/New_York")),
        ("00005.HK", "custom", ("CUSTOM", "Asia/Hong_Kong")),
    ],
)
def test_market_scope_preserves_override_and_exchange_time(
    symbol: str, market: str, expected: tuple[str, str]
) -> None:
    assert parse_market_scope(symbol, market) == expected


@pytest.mark.parametrize(
    "value",
    [
        "2026-08-20T11:00:00+08:00",
        "2026-08-20T03:00:00Z",
        datetime(2026, 8, 20, 3, tzinfo=UTC),
    ],
)
def test_parse_explicit_offsets(value: str | datetime) -> None:
    assert parse_market_timestamp(value, "cutoff_at") == datetime(
        2026, 8, 20, 3, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("2026-08-20", "market_data_datetime_naive"),
        ("not-a-date", "market_data_datetime_invalid"),
    ],
)
def test_invalid_timestamp_reports_its_field(value: str, code: str) -> None:
    with pytest.raises(MarketDataServiceError, match="published_at") as raised:
        parse_market_timestamp(value, "published_at")
    assert raised.value.code == code


def test_declared_fund_remains_resolver_decision() -> None:
    assert parse_asset_type("fund") is None
    with pytest.raises(MarketDataServiceError) as raised:
        parse_asset_type("other")
    assert (raised.value.code, raised.value.status_code) == (
        "asset_family_invalid",
        422,
    )
