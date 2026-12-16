from datetime import date

import pytest

from research_system.strategies.backtesting.benchmarks import (
    buy_hold_benchmark,
    category_benchmark,
    index_benchmark,
    parse_benchmark_config,
    static_holdings_benchmark,
)
from research_system.strategies.backtesting.market_data_gateway import (
    MarketBar,
    MarketDataGateway,
)
from research_system.strategies.contracts import BacktestMode
from research_system.strategies.errors import StrategyDomainError

START = date(2026, 11, 3)
END = date(2026, 11, 4)


def test_fund_switches_and_custom_name() -> None:
    assert parse_benchmark_config(
        BacktestMode.FUND_ONLY, {"category_index": False, "custom_code": " SH000300 "}
    ) == {
        "fund_buy_and_hold": True,
        "initial_disclosed_weights_static": False,
        "category_index": False,
        "hs300": False,
        "custom_code": "SH000300",
        "custom_name": "SH000300",
    }


@pytest.mark.parametrize("config", [{"hs300": 1}, {"unexpected": True}])
def test_bad_benchmark_config_keeps_domain_error(config: dict[str, object]) -> None:
    with pytest.raises(StrategyDomainError) as error:
        parse_benchmark_config(BacktestMode.HOLDINGS_PORTFOLIO, config)
    assert error.value.code == "invalid_benchmark_config"


def test_category_prefers_explicit_code_after_normalizing_exchange() -> None:
    assert category_benchmark({"tracking_index_code": "SZ399006.SZ", "benchmark": "沪深300"}) == (
        "399006",
        "沪深300",
    )
    assert category_benchmark({"description": "中证500指数"}) == ("000905", "中证500")


def test_holdings_exclude_warmup_and_keep_unpriced_weight_in_cash() -> None:
    bars: list[MarketBar] = [
        {"date": "2026-11-02", "open": 1, "close": 1},
        {"date": START.isoformat(), "open": 4, "close": 3},
        {"date": END.isoformat(), "open": 3, "close": 5},
    ]
    assert buy_hold_benchmark(bars, START, END)["return_pct"] == 25.0
    assert static_holdings_benchmark(
        [{"target_weights": {"priced": 0.4, "thin": 0.3}}, {"target_weights": {"priced": 0.9}}],
        {"priced": bars, "thin": bars[-1:]},
        START,
        END,
    ) == {"status": "available", "return_pct": 10.0, "invested_weight": 0.4, "cash_weight": 0.6}


def test_unavailable_index_leaves_market_hashes_unchanged() -> None:
    gateway = MarketDataGateway(series_loader=lambda *_: [])
    hashes = {"portfolio": "kept"}
    result = index_benchmark(
        gateway, code="000300", name="沪深300", start_date=START, end_date=END, market_hashes=hashes
    )
    assert result["status"] == "unavailable"
    assert result["symbol"] == "000300"
    assert hashes == {"portfolio": "kept"}
