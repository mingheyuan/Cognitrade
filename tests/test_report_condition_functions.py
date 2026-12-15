"""The five ledger calculations can be checked without a database or market gateway."""

from __future__ import annotations

from copy import deepcopy
from datetime import date

import pytest

from research_system.contracts.execution_plan import ExecutionPlan, PlanPrices
from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.report_condition_ledger import (
    Audit,
    BuyOrder,
    Holding,
    SellOrder,
    Signal,
    TradingTerms,
    allocate_cash,
    book_fills,
    evaluate_entry,
    evaluate_exit,
    renew_buy_order,
    select_signal,
)

DAY = "2026-08-04"
SYMBOL = "688012"


@pytest.fixture
def terms() -> TradingTerms:
    signal = Signal(
        {"id": "new", "effective_from": DAY, "expires_after": "2026-08-06", "source_report_set_id": "daily"},
        ExecutionPlan(
            prices=PlanPrices(stop=8.5, entry=9.2, target=12.5),
            executable=True,
            entry_permitted=True,
            price_basis_verified=True,
            original_disclosed_weight_pct=25,
            max_single_stock_pct=15,
            entry_fraction=0.5,
            source_artifact_id="native",
        ),
    )
    active = signal.executable()
    assert active is not None
    return active


def test_select_signal_preserves_row_identity_and_defers_validation_of_future_plans() -> None:
    latest: dict[str, object] = {"as_of_date": "2026-08-03", "effective_from": DAY, "revision": 2}
    rows: list[dict[str, object]] = [
        latest,
        {**latest, "revision": 1},
        {**latest, "as_of_date": "2026-07-31", "revision": 5},
        {"effective_from": "2026-08-05"},
    ]
    assert select_signal(rows, DAY) is latest
    with pytest.raises(ValueError, match="missing required as_of_date"):
        select_signal(rows, "2026-08-05")


@pytest.mark.parametrize(
    "price,reason",
    [(8.5, "close_at_or_below_stop"), (9.2, "entry_condition_met"), (9.21, "entry_price_not_reached")],
)
def test_evaluate_entry_keeps_stop_exclusive_and_limit_inclusive(
    terms: TradingTerms, price: float, reason: str
) -> None:
    original = deepcopy(terms)
    result = evaluate_entry(SYMBOL, DAY, terms.signal, price, 100_000, set())
    assert result.decision["reason"] == reason
    assert isinstance(result.order, BuyOrder) == (price == 9.2)
    assert terms == original


@pytest.mark.parametrize("price,condition", [(8.5, "stop"), (9.2, None), (12.5, "target")])
def test_evaluate_exit_uses_locked_levels_and_does_not_expire_the_position(
    terms: TradingTerms,
    price: float,
    condition: str | None,
) -> None:
    holding = Holding(100, date.fromisoformat(DAY), terms)
    result = evaluate_exit(SYMBOL, "2026-08-10", holding, price)
    if condition is None:
        assert result.order is None and result.decision["reason"] == "exit_conditions_not_met"
    else:
        assert isinstance(result.order, SellOrder) and result.order.condition == condition
        assert result.decision["signal_id"] == "new"


def test_allocate_cash_applies_the_weight_cap_before_the_entry_fraction(terms: TradingTerms) -> None:
    assert allocate_cash(terms, 100_000) == 7_500.0
    assert allocate_cash(terms, 60_000) == 4_500.0


def test_rolled_buy_retains_the_original_trigger_equity(terms: TradingTerms) -> None:
    previous = Signal(
        {**terms.signal.row, "id": "old"}, terms.plan.model_copy(update={"original_disclosed_weight_pct": 10})
    )
    result = evaluate_entry(SYMBOL, DAY, previous, 9.1, 100_000, set())
    assert isinstance(result.order, BuyOrder)
    renewed = renew_buy_order(SYMBOL, "2026-08-05", result.order, terms.signal, set())
    assert isinstance(renewed, BuyOrder)
    assert renewed.rolled_from == "old" and renewed.budget == 7500
    assert result.order.budget == 5000 and result.order.rolled_from is None


@pytest.mark.parametrize("side,cash_after", [("buy", 8995.0), ("sell", 10994.0)])
def test_book_fills_preserves_fee_direction_and_trade_lineage(
    terms: TradingTerms, side: str, cash_after: float
) -> None:
    adapter = ExchangeExecutionAdapter(
        board_lot=100, commission_rate=0.001, minimum_commission=5, stamp_duty_rate=0.001, model_id="test"
    )
    order = (
        BuyOrder(terms, "entry", DAY, 9.1, 100_000, 7_500, "old")
        if side == "buy"
        else SellOrder(terms, "target", DAY, 12.6)
    )
    before = deepcopy(order)
    day = date(2026, 8, 5)
    audit = Audit(SYMBOL, day.isoformat(), "open", terms.signal, order.condition, 10.0)
    fill = book_fills(
        InstrumentResolver.resolve_stock(SYMBOL),
        day,
        order,
        10.0,
        100,
        10_000,
        adapter,
        audit,
        "next_real_open_fill",
    )
    assert fill.cash == cash_after and fill.gross == 1000
    assert fill.trade["source_report_set_id"] == "daily" and fill.trade["source_artifact_id"] == "native"
    assert fill.trade["locked_plan_signal_id"] == "new"
    assert fill.decision.get("rolled_from_signal_id") == ("old" if side == "buy" else None)
    assert order == before
