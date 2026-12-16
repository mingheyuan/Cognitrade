from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.subagents import runtime
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.execution_graph import ExecutionGraph, ExecutionNode


def _record(kind: str, content: dict[str, object]) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_type=kind,
        artifact_id=kind,
        thread_id="thread",
        request_id="request",
        run_id="local",
        producer=ArtifactProducer(executor="offline", capability="analysis"),
        source_refs=[{"type": "fixture", "id": kind}],
        content=content,
        confidence=0.7,
    )


@pytest.fixture
def context(tmp_path: Path) -> ExecutionNodeContext:
    return ExecutionNodeContext(
        run_id="local",
        thread_id="thread",
        request_id="request",
        user_id="owner",
        tenant_id="team",
        graph=ExecutionGraph(domain_id="finance_ashare", objective="offline"),
        node=ExecutionNode(
            node_kind="subagent",
            node_id="analysis",
            executor="offline",
            capability="analysis",
            inputs={
                "research_profile": "lite",
                "drift_threshold": 8,
                "benchmark_return": 2,
            },
        ),
        input_artifacts=[],
        artifact_board=ArtifactBoard(tmp_path / "local" / "artifact_board.jsonl"),
        cache_root=tmp_path,
        cancellation=Event(),
        deadline_at=15.0,
    )


def test_portfolio_zero_inputs_and_fund_code(context: ExecutionNodeContext) -> None:
    context.input_artifacts.append(
        _record(
            "user_request",
            {
                "query": "000001 600123",
                "fund_codes": ["000001"],
                "benchmark_return": 0,
                "drift_threshold": 0,
                "portfolio_holdings": [{"ticker": "00700.HK"}],
            },
        )
    )
    query = runtime.normalize_query(context).content
    assert query["symbols"] == ["00700.HK", "600123"]
    assert (query["benchmark_return"], query["drift_threshold"]) == (0, 0)


def test_original_evidence_indices_and_count(context: ExecutionNodeContext) -> None:
    context.input_artifacts.append(
        _record(
            "evidence_set",
            {"items": [None, {"symbol": "600123", "snapshot_type": "market"}]},
        )
    )
    review = runtime.review_thesis(context).content
    assert review["findings"][0]["evidence_index"] == 1
    assert review["evidence_comparison"]["fresh_evidence_count"] == 2
    assert review["evidence_comparison"]["fresh_symbols"] == ["600123"]


def test_native_progress_resets_only_on_new_cycle(
    context: ExecutionNodeContext,
) -> None:
    seen: list[int] = []

    def analyze(*args: object, **kwargs: object) -> dict[str, object]:
        assert kwargs["cancellation"] is context.cancellation
        assert kwargs["deadline_at"] == 15.0
        callback = cast(
            Callable[[dict[str, object]], None], kwargs["progress_callback"]
        )
        for stage, pct in [
            ("first", 71),
            ("next", 12),
            ("analysis_cycle", 4),
            ("last", 101),
        ]:
            callback({"stage": stage, "progress_percent": pct})
        return {"results": [], "quality_status": "degraded"}

    ctx = replace(
        context, progress_emitter=lambda event: seen.append(event["progress_percent"])
    )
    with patch.object(runtime, "execute_native_analysis", side_effect=analyze):
        result = runtime.execute_uzi_native_full_analysis(ctx)
    assert seen == [71, 71, 4, 99]
    assert result.confidence == 0.5


def test_match_by_resolved_ticker_keeps_unmatched_positions(
    context: ExecutionNodeContext,
) -> None:
    context.input_artifacts.extend(
        [
            _record(
                "normalized_query",
                {"portfolio_holdings": [{"ticker": "SEHK.700"}, {"ticker": "BRK.B"}]},
            ),
            _record(
                "uzi_native_analysis",
                {
                    "results": [
                        {"symbol": "BRK.A", "report_allowed": True},
                        {
                            "symbol": "Tencent",
                            "raw": {"ticker": "00700.HK"},
                            "report_allowed": True,
                            "self_review": {"warning_count": 2},
                        },
                    ]
                },
            ),
        ]
    )
    result = runtime.compose_uzi_portfolio_delivery(context)
    assessment = result.content["assessment"]
    assert result.parent_artifact_ids == ["normalized_query", "uzi_native_analysis"]
    assert result.content["report_allowed"] is True
    assert result.content["warning_count"] == 2
    assert assessment["ignored_analysis_symbols"] == ["BRK.A"]
    assert assessment["failed"] == [
        {
            "ticker": "BRK.B",
            "weight": 0.5,
            "note": "",
            "reason": "analysis_result_missing",
        }
    ]
    assert result.content["portfolio_holdings"][0]["resolved_ticker"] == "00700.HK"


def test_comparison_filters_failed_rows_but_retains_their_issues(
    context: ExecutionNodeContext,
) -> None:
    context.input_artifacts.append(
        _record(
            "uzi_native_analysis",
            {
                "results": [
                    {
                        "symbol": "600010",
                        "synthesis": {"overall_score": 0},
                        "report_allowed": True,
                    },
                    {
                        "symbol": "600020",
                        "report_allowed": False,
                        "self_review": {
                            "issues": [
                                {"severity": "critical", "message": "review blocked"}
                            ]
                        },
                    },
                    {
                        "symbol": "600030",
                        "synthesis": {"overall_score": 9},
                        "report_allowed": True,
                    },
                ]
            },
        )
    )
    report = runtime.compose_stock_comparison_delivery(context).content
    assert report["report_allowed"] is True
    assert report["risk"] == ["review blocked"]
    assert report["critical_count"] == 0
    assert [row["symbol"] for row in report["comparison"]["ranked_results"]] == [
        "600030",
        "600010",
    ]
    assert report["assessment"]["failed"][0]["ticker"] == "600020"
