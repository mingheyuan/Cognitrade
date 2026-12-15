from datetime import date

import pytest

from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.portfolio_ledger import (
    run_holdings_portfolio,
)
from research_system.strategies.errors import StrategyDomainError


def rebalance(second_gate: str) -> dict[str, object]:
    a, b = "600001", "000002"
    days = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05"]
    permission = {
        "state": "ALLOW_BUY",
        "as_of_date": days[0],
        "effective_from": days[0],
    }
    return run_holdings_portfolio(
        instruments={s: InstrumentResolver.resolve_stock(s) for s in (b, a)},
        bars_by_symbol={
            s: [{"date": d, "open": 10, "close": 10} for d in days] for s in (a, b)
        },
        events_by_symbol={
            s: [
                {
                    "date": days[0],
                    "side": "buy",
                    "signal_id": "entry",
                    "signal_ids": [s, "entry"],
                }
            ]
            for s in (a, b)
        },
        stock_signals={s: [dict(permission, id=s)] for s in (a, b)},
        fund_signals=[
            dict(permission, id="f1"),
            {
                "as_of_date": days[2],
                "effective_from": days[2],
                "state": second_gate,
                "id": "f2",
            },
        ],
        report_schedule=[
            {
                "id": "first",
                "as_of_date": days[0],
                "effective_date": days[0],
                "target_weights": {a: 1.0},
            },
            {
                "id": "next",
                "as_of_date": days[2],
                "effective_date": days[2],
                "target_weights": {b: 1.0},
            },
        ],
        adapter=ExchangeExecutionAdapter(
            board_lot=100, commission_rate=0, minimum_commission=0, model_id="test"
        ),
        initial_cash=10000,
        start_date=date(2026, 3, 2),
        end_date=date(2026, 3, 5),
        max_single_stock_pct=100,
        drift_pct_points=100,
    )


def test_switch_sells_before_buying_and_keeps_signal_order() -> None:
    result = rebalance("ALLOW_BUY")
    trades = result["trades"]
    assert isinstance(trades, list)
    assert [(row["symbol"], row["side"], row["cash_after"]) for row in trades] == [
        ("600001", "buy", 0),
        ("600001", "sell", 10000),
        ("000002", "buy", 0),
    ]
    assert trades[0]["signal_ids"] == ["entry", "600001", "f1"]
    assert trades[1]["signal_ids"] == ["600001", "f2"]
    assert (
        trades[1]["source_report_set_id"] == trades[2]["source_report_set_id"] == "next"
    )
    assert trades[1]["date"] == trades[2]["date"] == "2026-03-04"
    assert result["ending_positions"] == {"000002": 1000, "600001": 0}


@pytest.mark.parametrize(
    ("gate", "quantity"), [("BLOCKED", 1000), ("WATCH", 1000), ("AVOID", 0)]
)
def test_permission_change_alone_only_forces_exit_on_avoid(
    gate: str, quantity: int
) -> None:
    assert rebalance(gate)["ending_positions"] == {"000002": 0, "600001": quantity}


def test_empty_universe_uses_only_supplied_in_range_trading_days() -> None:
    def run(days: list[date]) -> dict[str, object]:
        return run_holdings_portfolio(
            instruments={},
            bars_by_symbol={},
            events_by_symbol={},
            stock_signals={},
            fund_signals=[],
            report_schedule=[],
            adapter=ExchangeExecutionAdapter(
                board_lot=100, commission_rate=0, minimum_commission=0, model_id="test"
            ),
            initial_cash=10000,
            start_date=date(2026, 3, 2),
            end_date=date(2026, 3, 5),
            max_single_stock_pct=50,
            drift_pct_points=1,
            fallback_trading_days=days,
        )

    with pytest.raises(StrategyDomainError) as caught:
        run([])
    assert caught.value.code == "market_history_unavailable"
    curve = run([date(2026, 3, n) for n in (6, 5, 3, 1)])["equity_curve"]
    assert isinstance(curve, list)
    assert [(row["date"], row["equity"]) for row in curve] == [
        ("2026-03-03", 10000),
        ("2026-03-05", 10000),
    ]
