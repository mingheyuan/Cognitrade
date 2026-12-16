import sys
from datetime import date
from types import ModuleType
from unittest.mock import Mock, call, patch

import pytest

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.errors import StrategyDomainError

START = date(2026, 3, 2)
END = date(2026, 3, 4)
ETF = InstrumentResolver.resolve_fund({"fund_type": "ETF"}, code="510001")
INDEX = InstrumentResolver.resolve_index("000300")


def test_fund_requests_in_order_and_does_not_log_provider_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ak = Mock()
    ak.fund_etf_hist_em.side_effect = RuntimeError("sensitive fund request")
    frame = ak.fund_lof_hist_em.return_value
    frame.to_dict.return_value = [{"date": END, "close": 3.8}]
    with patch.dict(sys.modules, {"akshare": ak}):
        result = MarketDataGateway().get_series(
            ETF, start_date=START, end_date=END, as_of_date=END
        )
    kwargs = {
        "symbol": "510001",
        "period": "daily",
        "start_date": "20260302",
        "end_date": "20260304",
        "adjust": "",
    }
    assert ak.mock_calls == [
        call.fund_etf_hist_em(**kwargs),
        call.fund_lof_hist_em(**kwargs),
        call.fund_lof_hist_em().to_dict("records"),
    ]
    assert result.source == {
        "provider": "eastmoney_via_akshare",
        "endpoint": "fund_lof_hist_em",
        "adjustment": "raw",
    }
    assert result.bars[0]["close"] == 3.8
    assert "backtest.fund_history failed type=RuntimeError count=" in caplog.text
    assert "sensitive fund request" not in caplog.text


def test_index_frame_error_and_request_error_both_reach_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ak = Mock()
    ak.stock_zh_index_hist_csindex.return_value.to_dict.side_effect = LookupError(
        "sensitive data"
    )
    ak.index_zh_a_hist.side_effect = RuntimeError("sensitive query")
    with (
        patch.dict(sys.modules, {"akshare": ak}),
        pytest.raises(StrategyDomainError) as error,
    ):
        MarketDataGateway().get_series(
            INDEX, start_date=START, end_date=END, as_of_date=END
        )
    kwargs = {"symbol": "000300", "start_date": "20260302", "end_date": "20260304"}
    assert ak.mock_calls == [
        call.stock_zh_index_hist_csindex(**kwargs),
        call.stock_zh_index_hist_csindex().to_dict("records"),
        call.index_zh_a_hist(period="daily", **kwargs),
    ]
    assert (error.value.code, error.value.status_code) == (
        "benchmark_history_unavailable",
        409,
    )
    assert error.value.details == {
        "provider_attempts": [
            "stock_zh_index_hist_csindex:LookupError",
            "index_zh_a_hist:RuntimeError",
        ]
    }
    for kind in ("LookupError", "RuntimeError"):
        assert f"backtest.index_history failed type={kind} count=" in caplog.text
    assert "sensitive" not in caplog.text


def test_absent_fund_endpoints_are_not_failed_attempts() -> None:
    with (
        patch.dict(sys.modules, {"akshare": ModuleType("akshare")}),
        pytest.raises(StrategyDomainError) as error,
    ):
        MarketDataGateway().get_series(
            ETF, start_date=START, end_date=END, as_of_date=END
        )
    assert (error.value.code, error.value.status_code) == (
        "fund_market_history_unavailable",
        409,
    )
    assert error.value.details == {"provider_attempts": []}


def test_uninstalled_provider_has_a_separate_error() -> None:
    with (
        patch.dict(sys.modules, {"akshare": None}),
        pytest.raises(StrategyDomainError) as error,
    ):
        MarketDataGateway().get_series(
            INDEX, start_date=START, end_date=END, as_of_date=END
        )
    assert (error.value.code, error.value.status_code) == (
        "benchmark_history_unavailable",
        503,
    )
    assert error.value.details == {}


def test_published_fund_prices_do_not_require_the_optional_provider() -> None:
    published = Mock()
    published.get_market_data.return_value = {
        "sections": {"kline": {"bars": [{"date": END, "close": 2.5}]}},
        "sources": {"kline": {"origin": "published"}},
    }
    with patch.dict(sys.modules, {"akshare": None}):
        result = MarketDataGateway(published).get_series(
            ETF, start_date=START, end_date=END, as_of_date=END
        )
    published.get_market_data.assert_called_once_with(
        "510001", refresh=False, as_of_date=END
    )
    assert result.source == {"origin": "published"}
    assert result.bars[0]["close"] == 2.5
