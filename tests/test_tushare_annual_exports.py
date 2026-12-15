"""Annual financial amounts and their evidence stay on the same fiscal basis."""

from copy import deepcopy

from research_system.adapters.tushare import global_financials
from research_system.adapters.vendors import tushare_global_financials as legacy


def test_global_comparison_entry_points_are_shared() -> None:
    assert legacy.merge_annual_facts is global_financials.merge_annual_facts
    assert (
        legacy.collect_preferred_global_financials
        is global_financials.collect_preferred_global_financials
    )


def test_ratios_and_cash_flows_use_the_retained_fields_without_mutating_inputs() -> None:
    day = "2025-12-27"
    primary: global_financials.AnnualFacts = {
        "currency": "USD",
        "periods": {day: {"revenue": 100, "net_income": 0, "operating_cash_flow": 20}},
    }
    secondary: global_financials.AnnualFacts = {
        "currency": "USD",
        "periods": {
            day: {"revenue": 200, "net_income": 20, "gross_profit": 35, "capital_expenditure": -4}
        },
        "field_provenance": {f"periods.{day}.gross_profit": {"source_interface": "annual"}},
    }
    originals = deepcopy((primary, secondary))
    result = global_financials.merge_annual_facts(primary, secondary, provider="secondary")
    amounts = result["periods"][day]
    assert amounts["revenue"] == 100
    assert amounts["net_margin"] == 0
    assert amounts["gross_margin"] == 35
    assert amounts["free_cash_flow"] == 16
    result["field_provenance"][f"periods.{day}.gross_profit"]["source_interface"] = "changed"
    assert (primary, secondary) == originals


def test_missing_report_currency_does_not_supply_amounts() -> None:
    assert (
        global_financials.merge_annual_facts(
            None, {"periods": {"2024-12-31": {"gross_profit": 100}}}, provider="secondary"
        )
        == {}
    )
