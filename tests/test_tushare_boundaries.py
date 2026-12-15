"""Failure traces must distinguish incomplete evidence from no records."""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors import tushare_fx_adapter as fx
from research_system.adapters.vendors import tushare_global_financials as financials
from research_system.runtime.platform.settings import Settings


def source_settings() -> Settings:
    return Mock(
        spec=Settings,
        tushare_proxy_token=None,
        tushare_proxy_url=None,
        tushare_token="offline",
        tushare_request_timeout_seconds=1.0,
    )


@pytest.mark.parametrize(
    ("failure", "category", "retryable"),
    [
        (TimeoutError("restricted-query"), "TimeoutError", True),
        (
            PermissionError("permission denied restricted-query"),
            "PermissionDenied",
            False,
        ),
        (TushareClientError("rate limit restricted-query"), "RateLimited", True),
    ],
)
def test_optional_failures_keep_the_requested_table_and_error_category(
    failure: Exception, category: str, retryable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    client = Mock(timeout=1.0)
    client.query.side_effect = [failure, None, None]
    trace: list[dict[str, object]] = []
    with patch.object(financials, "create_tushare_client", return_value=client):
        result = financials.collect_preferred_global_financials(
            "000001.SZ",
            settings=source_settings(),
            as_of_date=date(2026, 9, 30),
            trace=trace,
        )
    assert result == {}
    assert trace[0]["interface_errors"] == [{"api": "income", "error_type": category}]
    assert trace[0]["interfaces"] == ["income", "balancesheet", "cashflow"]
    assert f"retryable={retryable}" in caplog.text
    assert "restricted-query" not in caplog.text + repr(trace)


def test_catalogue_failure_keeps_the_independent_daily_interface(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = Mock(timeout=1.0)
    frame = Mock(empty=False)
    frame.to_dict.return_value = [
        {
            "ts_code": "EURUSD.FXCM",
            "trade_date": "20250901",
            "bid_close": 1.2,
            "ask_close": 1.4,
        }
    ]
    client.query.side_effect = [
        PermissionError("permission denied restricted-query"),
        *([frame] * 6),
    ]
    with patch.object(fx, "create_tushare_client", return_value=client):
        rates = fx.collect_preferred_fx_rates(
            "EUR", years=2, settings=source_settings(), as_of_date=date(2026, 9, 30)
        )
    assert rates == {"2025": 1.3}
    assert rates.metadata["2025"]["direction"] == "direct"
    assert "retryable=False" in caplog.text
    assert "restricted-query" not in caplog.text


def test_one_source_failure_is_counted_without_recording_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = source_settings()
    settings.tushare_proxy_token = "mock"
    settings.tushare_proxy_url = "https://example.invalid"
    attempts: list[dict[str, object]] = []
    client = Mock(timeout=1.0)
    client.query.return_value = None
    with patch.object(
        router,
        "create_tushare_client",
        side_effect=[TimeoutError("restricted-query"), client],
    ):
        router.collect_preferred_dimension(
            "7_industry",
            "000001.SZ",
            settings=settings,
            as_of_date=date(2026, 9, 30),
            trace=attempts,
        )
    assert [entry["status"] for entry in attempts] == [
        "provider_unavailable",
        "no_data",
    ]
    assert "tushare.dimension failed type=TimeoutError count=" in caplog.text
    assert "restricted-query" not in caplog.text + repr(attempts)


def test_interrupted_fx_page_never_contributes_a_partial_year() -> None:
    client = Mock(timeout=1.0)
    full_page = Mock(empty=False)
    full_page.to_dict.return_value = [
        {
            "ts_code": "EURUSD.FXCM",
            "trade_date": "20250901",
            "bid_close": 1.2,
            "ask_close": 1.4,
        }
    ] * 1000
    client.query.side_effect = [
        None,
        None,
        full_page,
        TimeoutError("page two"),
        None,
        None,
        None,
        None,
    ]
    with patch.object(fx, "create_tushare_client", return_value=client):
        rates = fx.collect_preferred_fx_rates(
            "EUR", years=2, settings=source_settings(), as_of_date=date(2026, 9, 30)
        )
    assert rates == {}
    assert [call.kwargs["offset"] for call in client.query.call_args_list[2:4]] == [
        0,
        1000,
    ]
    assert rates.trace[1]["year"] == "2025"
    assert rates.trace[1]["error_type"] == "TimeoutError"
    assert rates.trace[1]["status"] == "provider_unavailable"
