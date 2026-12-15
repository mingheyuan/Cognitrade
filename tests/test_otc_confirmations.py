import json
from datetime import date

import pytest

from research_system.strategies.backtesting.adapters import OTCExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.portfolio_ledger import run_otc_single_asset
from research_system.strategies.errors import StrategyDomainError


def run_orders(adapter: OTCExecutionAdapter) -> dict[str, object]:
    days = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"]
    return run_otc_single_asset(
        instrument=InstrumentResolver.resolve_fund(
            {"fund_type": "混合型"}, code="001234"
        ),
        bars=[
            {"date": day, "close": nav}
            for day, nav in zip(days, [1, 1.5, 4, 2, 3], strict=True)
        ],
        events=[
            {"date": days[0], "side": "buy", "signal_id": "in"},
            {"date": days[1], "side": "sell", "signal_id": "out"},
        ],
        initial_cash=1000,
        start_date=date(2026, 3, 2),
        end_date=date(2026, 3, 6),
        adapter=adapter,
    )


def test_redemption_waits_for_subscription_and_uses_confirmation_nav() -> None:
    result = run_orders(OTCExecutionAdapter(0, 0, 2, 1, False))
    trades = result["trades"]
    assert isinstance(trades, list)
    assert [
        (
            row["side"],
            row["order_date"],
            row["date"],
            row["price"],
            row["quantity"],
            row["signal_id"],
        )
        for row in trades
    ] == [
        ("buy", "2026-03-03", "2026-03-05", 2, 500, "in"),
        ("sell", "2026-03-05", "2026-03-06", 3, 500, "out"),
    ]
    assert result["ending_positions"] == {"001234": 0}
    assert trades[-1]["cash_after"] == 1500


def test_curve_preserves_integer_zero_when_no_purchase_is_pending() -> None:
    result = run_orders(OTCExecutionAdapter(0, 0, 2, 1, False))
    curve = result["equity_curve"]
    assert isinstance(curve, list)
    assert (
        json.dumps([row["pending_confirmation_value"] for row in curve])
        == "[0, 1000.0, 1000.0, 0, 0]"
    )
    assert [row["equity"] for row in curve] == [1000, 1000, 1000, 1000, 1500]


def test_only_submitted_sides_use_assumed_trading_status() -> None:
    result = run_orders(OTCExecutionAdapter(0, 0, 2, 1, True))
    details = result["execution_adapter"]
    assert isinstance(details, dict)
    assert [
        (row["date"], row["side"], row["reason"])
        for row in details["open_status_assumptions"]
    ] == [
        ("2026-03-03", "buy", "historical_purchase_status_unavailable"),
        ("2026-03-05", "sell", "historical_redemption_status_unavailable"),
    ]


def test_blocking_policy_reports_order_day_before_confirmation() -> None:
    with pytest.raises(StrategyDomainError) as caught:
        run_orders(
            OTCExecutionAdapter(0, 0, 2, 1, True, missing_open_status_policy="block")
        )
    assert caught.value.code == "otc_purchase_status_unavailable"
    assert caught.value.details == {"date": "2026-03-03", "side": "buy"}
