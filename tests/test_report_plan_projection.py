from collections.abc import Callable
from types import SimpleNamespace

import pytest

from research_system.contracts.execution_plan import ExecutionPlan
from research_system.strategies.contracts import (
    FactorEntryPolicy,
    FactorEntryRule,
    ReportConditionRules,
    StrategyDocumentV2,
)
from research_system.strategies.models import DailyReportNode, DailyReportSet
from research_system.strategies.report_conditions import report_condition_calculation
from tests.test_report_condition_backtesting import (
    make_condition_report,
    make_report_node,
)


@pytest.fixture
def node() -> DailyReportNode:
    make: Callable[[], SimpleNamespace] = make_report_node
    return DailyReportNode(**vars(make()))


@pytest.fixture
def report() -> DailyReportSet:
    make: Callable[[], SimpleNamespace] = make_condition_report
    return DailyReportSet(**vars(make()))


def test_missing_entry_blocks_execution_without_invalidating_the_price_source(
    node: DailyReportNode, report: DailyReportSet
) -> None:
    del node.source_json["synthesis"]["dashboard"]["battle_plan"]["entry"]
    result = report_condition_calculation(node, report, StrategyDocumentV2())
    plan = ExecutionPlan.model_validate(result["execution_plan"])
    assert result["state"] == "BLOCKED"
    assert result["reasons"] == ["battle_plan_prices_not_executable"]
    assert plan.prices.entry is None
    assert plan.price_basis_verified is True
    assert plan.entry_permitted is False
    assert plan.suggested_collection is None


def test_wrong_price_order_precedes_the_mismatch_with_the_reference(
    node: DailyReportNode, report: DailyReportSet
) -> None:
    node.source_json["synthesis"]["dashboard"]["battle_plan"]["stop"] = 9.3
    result = report_condition_calculation(node, report, StrategyDocumentV2())
    plan = ExecutionPlan.model_validate(result["execution_plan"])
    assert plan.errors == [
        "battle_plan_price_order_invalid",
        "battle_plan_reference_price_mismatch",
    ]
    assert result["reasons"] == plan.errors
    assert plan.executable is False
    assert plan.price_basis_verified is False
    assert plan.suggested_collection is not None
    assert plan.suggested_collection["symbols"] == [node.subject_code]


def test_unevaluated_reference_price_keeps_the_original_suppression_of_collection(
    node: DailyReportNode, report: DailyReportSet
) -> None:
    node.source_json["reference_price_evidence"]["status"] = "not_evaluated"
    result = report_condition_calculation(node, report, StrategyDocumentV2())
    plan = ExecutionPlan.model_validate(result["execution_plan"])
    assert plan.errors == ["report_reference_price_unverified"]
    assert plan.suggested_collection is None
    assert plan.entry_permitted is False


def test_matching_nested_symbol_retains_the_native_artifact_and_source_field(
    node: DailyReportNode, report: DailyReportSet
) -> None:
    source = node.source_json
    source["results"] = [
        {"symbol": "600001.SH", "synthesis": {"verdict_label": "回避"}},
        {"symbol": node.subject_code, "synthesis": source.pop("synthesis")},
    ]
    source.update(
        canonical_artifact_id="native",
        canonical_content_hash=node.content_hash,
        context_link_artifact_id="link",
    )
    result = report_condition_calculation(node, report, StrategyDocumentV2())
    plan = ExecutionPlan.model_validate(result["execution_plan"])
    assert plan.source_field == "results[1].synthesis.dashboard.battle_plan"
    assert plan.source_artifact_id == "native"
    assert plan.source_content_hash == node.content_hash
    assert plan.entry_permitted is True


@pytest.mark.parametrize(
    ("threshold", "reason"),
    [(65, "factor_entry_rules_met"), (66, "native_positive_verdict")],
)
def test_native_or_factor_reason_tracks_the_rule_that_admitted_entry(
    node: DailyReportNode, report: DailyReportSet, threshold: float, reason: str
) -> None:
    policy = FactorEntryPolicy(
        mode="native_or_factor",
        rules=[
            FactorEntryRule(factor_id="uzi_overall_score", op=">=", threshold=threshold)
        ],
        entry_price_mode="next_open_market",
        min_active_panel_ratio=None,
    )
    document = StrategyDocumentV2(
        report_signal=ReportConditionRules(factor_entry=policy)
    )
    result = report_condition_calculation(node, report, document)
    assert result["state"] == "ALLOW_BUY"
    assert result["reasons"] == [reason]
    assert (
        ExecutionPlan.model_validate(result["execution_plan"]).entry_price_mode
        == "next_open_market"
    )
