from datetime import date

import pytest

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.portfolio_ledger import (
    require_as_of_date,
    summarize_ledger,
    trade_payload,
)
from research_system.strategies.errors import StrategyDomainError


def test_report_date_is_required_for_an_effective_signal() -> None:
    assert require_as_of_date({"as_of_date": "2026-08-03"}, "signal") == "2026-08-03"
    with pytest.raises(ValueError, match="signal missing required as_of_date"):
        require_as_of_date({"effective_from": "2026-08-04"}, "signal")


def test_trade_payload_and_final_equity_agree_on_cash_fees_and_attribution() -> None:
    trade = trade_payload(
        instrument=InstrumentResolver.resolve_stock("688012"), day=date(2026, 8, 4),
        side="buy", quantity=100, price=10, gross=1000, fees={"total": 5.0}, cash_after=995,
        event={"signal_id": "a", "signal_ids": ["a", "b"], "source_report_set_id": "report"},
        order_date="2026-08-03",
    )
    assert trade["signal_ids"] == ["a", "b"]
    assert trade["order_date"] == "2026-08-03" and trade["source_report_set_id"] == "report"
    result = summarize_ledger(
        initial_cash=2000.0, curve=[{"equity": 2000.0}, {"equity": 1995.0}], trades=[trade],
        total_fees=5.0, turnover=1000.0, positions={"688012.SH": 100}, adapter={"board_lot": 100},
    )
    assert result["trades"] == [trade]
    assert result["metrics"]["total_fees"] == 5.0
    assert result["metrics"]["max_drawdown_pct"] == -0.25
    assert result["metrics"]["final_equity"] == trade["cash_after"] + trade["gross_value"]


def test_empty_equity_curve_is_an_explicit_failure() -> None:
    with pytest.raises(StrategyDomainError) as caught:
        summarize_ledger(initial_cash=1000, curve=[], trades=[], total_fees=0, turnover=0, positions={}, adapter={})
    assert caught.value.code == "backtest_empty_curve"
