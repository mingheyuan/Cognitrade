from datetime import date

import pytest

from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.portfolio_ledger import (
    run_exchange_single_asset,
)


def run_example(
    events: list[dict[str, str]], cash: float, start: int
) -> dict[str, object]:
    return run_exchange_single_asset(
        instrument=InstrumentResolver.resolve_stock("600001"),
        bars=[
            {"date": "2026-03-02", "open": 5, "close": 8},
            {"date": "2026-03-03", "open": 10, "close": 12},
            {"date": "2026-03-04", "open": 11, "close": 14},
        ],
        events=events,
        adapter=ExchangeExecutionAdapter(
            board_lot=100,
            commission_rate=0,
            minimum_commission=5,
            model_id="example",
            stamp_duty_rate=0.001,
        ),
        initial_cash=cash,
        start_date=date(2026, 3, start),
        end_date=date(2026, 3, 4),
    )


def test_next_open_execution_and_fee_attribution() -> None:
    events = [
        {"date": "2026-03-02", "side": "buy", "signal_id": "a"},
        {"date": "2026-03-02", "side": "sell", "signal_id": "same_bar"},
        {"date": "2026-03-03", "side": "sell", "signal_id": "b"},
    ]
    result = run_example(events, 1005, 2)
    assert result["ending_positions"] == {"600001": 0}
    assert result["equity_curve"] == [
        {"date": "2026-03-02", "equity": 1005, "cash": 1005, "market_value": 0},
        {"date": "2026-03-03", "equity": 1200, "cash": 0, "market_value": 1200},
        {"date": "2026-03-04", "equity": 1093.9, "cash": 1093.9, "market_value": 0},
    ]
    trades = result["trades"]
    assert isinstance(trades, list)
    assert [
        (trade["side"], trade["price"], trade["signal_id"], trade["fees"]["total"])
        for trade in trades
    ] == [("buy", 10, "a", 5), ("sell", 11, "b", 6.1)]


@pytest.mark.parametrize(("cash", "start"), [(1004.99, 2), (1005.0, 3)])
def test_unfunded_or_pre_start_buy_is_not_carried_forward(
    cash: float, start: int
) -> None:
    result = run_example(
        [{"date": "2026-03-02", "side": "buy"}, {"date": "2026-03-04", "side": "buy"}],
        cash,
        start,
    )
    assert result["trades"] == []
    assert result["ending_positions"] == {"600001": 0}
