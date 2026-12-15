from __future__ import annotations

from copy import deepcopy
from datetime import date

import pytest
from pydantic import ValidationError

from research_system.contracts.execution_plan import ExecutionPlan
from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.report_condition_ledger import (
    run_report_conditions,
)
from research_system.strategies.contracts import StrategyDocumentV2


def test_legacy_plan_is_unverified_and_keeps_its_original_public_fields() -> None:
    original = {"prices": {"entry": 9, "stop": 8.5, "target": 12.0}, "entry_permitted": True}
    plan = ExecutionPlan.from_db(original)
    assert plan.price_basis_verified is None
    assert plan.entry_price_mode == "battle_plan_entry"
    assert plan.public_payload() == original
    assert plan.to_db() == {"schema_version": "1", **original}
    assert "schema_version" not in original


def test_versioned_blockers_and_native_terms_round_trip_exactly() -> None:
    data = {
        "schema_version": "1", "native_battle_plan": {"stop": "¥8.50", "entry": "观察"},
        "errors": ["battle_plan_prices_not_executable"], "entry_permitted": False,
        "prices": {"entry": None, "stop": 8.5, "target": 12}, "source_artifact_id": None,
        "execution_rules": {"factor_entry": None}, "executable": False,
    }
    plan = ExecutionPlan.from_db(data)
    assert plan.public_payload() == data
    assert plan.to_db() == data
    assert plan.prices.entry is None
    assert ExecutionPlan.parse_optional(plan) is plan


def test_pre_migration_signal_has_no_plan() -> None:
    assert ExecutionPlan.parse_optional(None) is None


@pytest.mark.parametrize("field,value", [("schema_version", "2"), ("entry_permitted", 1)])
def test_invalid_version_or_permission_is_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError, match=field):
        ExecutionPlan.from_db({field: value})


def test_raw_text_cannot_be_used_as_a_normalized_price() -> None:
    with pytest.raises(ValidationError) as caught:
        ExecutionPlan.from_db({"prices": {"entry": "private price narrative"}})
    assert caught.value.errors()[0]["loc"] == ("prices", "entry")
    assert "private price narrative" not in str(caught.value)


def test_legacy_and_typed_inputs_do_not_mutate_or_trade_without_proof() -> None:
    symbol = "688012.SH"
    plan = {
        "entry_permitted": True, "executable": True,
        "prices": {"entry": 9.2, "stop": 8.5, "target": 12.5}, "source_field": "dashboard.battle_plan",
    }
    original = deepcopy(plan)
    outcomes = []
    for value in (plan, ExecutionPlan.from_db(plan)):
        signal = {
            "id": "signal", "as_of_date": "2026-08-03", "effective_from": "2026-08-04",
            "expires_after": "2026-08-06", "revision": 1, "execution_plan": value,
        }
        result = run_report_conditions(
            instruments={symbol: InstrumentResolver.resolve_stock("688012")},
            bars_by_symbol={symbol: [
                {"date": "2026-08-04", "open": 9.0, "close": 9.0},
                {"date": "2026-08-05", "open": 9.1, "close": 9.0},
            ]},
            stock_signals={symbol: [signal]},
            adapter=ExchangeExecutionAdapter.stock(StrategyDocumentV2()),
            initial_cash=100_000, start_date=date(2026, 8, 4), end_date=date(2026, 8, 5),
        )
        assert signal["execution_plan"] is value
        assert not result["trades"]
        assert result["execution_decisions"][0]["errors"] == ["report_reference_price_unverified"]
        outcomes.append(result)
    assert outcomes[0] == outcomes[1]
    assert plan == original
