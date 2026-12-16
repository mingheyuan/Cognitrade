"""Characterize frozen evidence, progress accounting and per-stock failure isolation."""

from __future__ import annotations

from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_392_analysis as analysis
from domain_packs.finance_ashare.subagents.uzi_llm_support import UziRequestCancelled
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    AnalysisStageProgress,
    WorkflowStageProgress,
)


def test_qualified_and_unscoped_rows_preserve_order_and_identity() -> None:
    first: dict[str, object] = {"symbol": "600000.SH", "snapshot_type": "basic"}
    other: dict[str, object] = {"symbol": "000001.SZ", "snapshot_type": "basic"}
    shared: dict[str, object] = {"snapshot_type": "macro"}
    selected = analysis.snapshot_rows_for_symbol([first, other, shared], "600000")
    assert len(selected) == 2
    assert selected[0] is first
    assert selected[1] is shared


def test_route_gap_does_not_invoke_model_or_drop_global_history() -> None:
    global_item: dict[str, object] = {"phase": "manifest"}
    stock_item: dict[str, object] = {"symbol": "600000.SH", "phase": "root"}
    with patch.object(analysis, "_execute_symbol") as execute:
        result = analysis.execute_native_analysis(
            [{"symbol": "600000", "facts": {"_uzi_symbol_route_failed": True}}],
            ["600000.SH", "600000"],
            profile="lite",
            llm_provider=None,
            recovery_history=[
                global_item,
                stock_item,
                dict(stock_item),
                {"symbol": "000001"},
            ],
        )
    execute.assert_not_called()
    assert result["recovery_history"] == [global_item, stock_item]
    assert result["critical_count"] == 1
    assert result["report_allowed"] is False
    assert result["quality_status"] == "quality_gate_blocked"


def test_concurrent_failure_keeps_request_order_and_successful_stock() -> None:
    completed = Event()

    def execute(
        rows: list[dict[str, object]], symbol: str, **options: object
    ) -> dict[str, object]:
        if symbol == "600000":
            if not completed.wait(timeout=5):
                raise TimeoutError("second worker did not start")
            raise ValueError("fixture")
        completed.set()
        return {
            "symbol": symbol,
            "quality_status": "available",
            "report_allowed": True,
            "self_review": {"critical_count": 0, "warning_count": 1},
            "recovery_history": options["recovery_history"],
        }

    provider = SimpleNamespace(
        settings=SimpleNamespace(uzi_portfolio_stock_concurrency=2)
    )
    with patch.object(analysis, "_execute_symbol", side_effect=execute) as execute_one:
        result = analysis.execute_native_analysis(
            [], ["600000", "000001", "600000.SH"], profile="lite", llm_provider=provider
        )
    assert execute_one.call_count == 2
    rows = cast(list[dict[str, object]], result["results"])
    assert [row["symbol"] for row in rows] == ["600000", "000001"]
    assert str(rows[0]["computation_error"]).startswith("ValueError:")
    assert rows[1]["report_allowed"] is True
    assert (result["critical_count"], result["warning_count"]) == (1, 1)
    assert result["quality_status"] == "degraded"


def test_cancelled_request_never_starts_a_stock() -> None:
    cancelled = Event()
    cancelled.set()
    with (
        patch.object(analysis, "_execute_symbol") as execute,
        pytest.raises(UziRequestCancelled),
    ):
        analysis.execute_native_analysis(
            [], ["600000"], profile="lite", llm_provider=None, cancellation=cancelled
        )
    execute.assert_not_called()


def test_revalidation_only_counts_each_stage_once() -> None:
    events: list[dict[str, object]] = []
    workflow = WorkflowStageProgress(
        events.append, totals={"analysis": 2, "roleplay": 1}
    )
    ledger = AnalysisStageProgress(workflow.phase("analysis"), total=2, cycle=1)
    ledger.complete("dimensions_1_5", ordinal=1, cache_hit=True)
    ledger.complete("dimensions_1_5", ordinal=1, cache_hit=False)
    ledger.complete("narrative_core", ordinal=2, cache_hit=False)
    workflow.phase("roleplay")({"completed_stages": 1})
    assert [e["workflow_completed_stages"] for e in events] == [1, 2, 3]
    assert workflow.percent == 90
    assert events[0]["cache_hit"] is True


def test_unknown_paths_remain_unresolved_for_grounding_gate() -> None:
    price = "raw.dimensions.0_basic.data.price"
    unknown = "unknown.fabricated.999"
    assert analysis.normalize_evidence_paths(
        [price, price, unknown], allowed_paths={price}, max_items=8
    ) == [price, unknown]
