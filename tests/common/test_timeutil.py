"""Date boundaries used in market feeds, reports, and stored event times."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from research_system.common.timeutil import (
    as_aware_utc,
    optional_timestamp_utc,
    parse_calendar_date,
    parse_calendar_iso,
    parse_calendar_key,
    parse_compact_iso_date,
    parse_date,
    parse_date_prefix_iso,
    parse_digit_date,
    parse_market_date_text,
    parse_numeric_date_key,
    parse_optional_date,
    parse_report_date,
    timestamp_iso,
    timestamp_utc,
    to_iso,
    utc_now,
    utc_now_iso,
)
from research_system.market_data.fund_holdings_adapter import (
    FundHoldingsAdapterError,
    parse_holdings_date,
)
from research_system.market_data.service import (
    MarketDataServiceError,
    parse_market_date,
)


def test_clock_outputs_are_utc() -> None:
    assert utc_now().tzinfo is UTC
    assert datetime.fromisoformat(utc_now_iso()).tzinfo is UTC


def test_sqlite_timestamps_restore_utc_and_convert_explicit_offsets() -> None:
    naive = datetime(2024, 2, 29, 19, 20, 30, 1234)
    expected = naive.replace(tzinfo=UTC)
    shanghai = expected.astimezone(timezone(timedelta(hours=8)))
    for value in (naive, expected, shanghai):
        assert as_aware_utc(value) == timestamp_utc(value) == expected
        assert optional_timestamp_utc(value) == expected
        assert to_iso(value) == timestamp_iso(value) == "2024-02-29T19:20:30.001234+00:00"


def test_absent_optional_timestamp_stays_absent() -> None:
    assert optional_timestamp_utc(None) is None
    assert to_iso(None) is None
    assert timestamp_iso(None) is None


def test_reports_keep_datetimes_but_disclosures_take_local_date() -> None:
    moment = datetime.fromisoformat("2024-03-01T00:01:02+08:00")
    assert parse_report_date(moment) is moment
    assert parse_calendar_date(moment) == date(2024, 3, 1)
    assert parse_holdings_date(moment) == date(2024, 3, 1)
    assert parse_date(moment.date()) == moment.date()
    with pytest.raises(ValueError):
        parse_date(moment)


def test_prefix_parsing_is_distinct_from_a_date_only_request() -> None:
    raw = "2024-02-29T23:59:59"
    assert parse_report_date(raw) == parse_optional_date(raw) == date(2024, 2, 29)
    assert parse_market_date("2024-02-29") == date(2024, 2, 29)
    with pytest.raises(MarketDataServiceError) as exc:
        parse_market_date(raw)
    assert exc.value.code == "market_data_date_invalid"
    assert isinstance(exc.value.__cause__, ValueError)


@pytest.mark.parametrize("raw", [None, "", True, "1,234%", float("inf"), float("nan"), "2023-02-29"])
def test_absent_or_invalid_dates_in_provider_data(raw: object) -> None:
    assert parse_optional_date(raw) is None
    assert parse_digit_date(raw) is None
    assert parse_calendar_iso(raw) is None
    assert parse_calendar_key(raw) == ""
    with pytest.raises(FundHoldingsAdapterError) as exc:
        parse_holdings_date(raw)
    assert exc.value.code == "as_of_date_invalid"


def test_numeric_keys_and_calendar_keys_handle_invalid_days_differently() -> None:
    assert parse_numeric_date_key("2023-02-29") == "20230229"
    assert parse_numeric_date_key("bad-date") == ""
    assert parse_calendar_key("2024-02-29T17:00:00") == "20240229"
    assert parse_calendar_iso("20240229") == "2024-02-29"
    assert parse_compact_iso_date("20240229") == "2024-02-29"
    with pytest.raises(ValueError):
        parse_compact_iso_date("20230229")


def test_routing_preserves_labels_or_formats_a_date_prefix() -> None:
    assert parse_market_date_text("20240229") == "2024-02-29"
    assert parse_market_date_text("2024-02-29T17:00:00") == "2024-02-29T17:00:00"
    assert parse_date_prefix_iso("2024-02-29T17:00:00") == "2024-02-29"
    assert parse_date_prefix_iso("2024-02") == "202402"
    assert parse_digit_date("截至2024年02月29日 15:00") == date(2024, 2, 29)
