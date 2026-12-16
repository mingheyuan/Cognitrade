from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import date
from threading import Event
from typing import Any, TypedDict, cast

from domain_packs.finance_ashare.subagents import runtime_evidence
from domain_packs.finance_ashare.subagents.fund_methodology import build_fund_analysis
from domain_packs.finance_ashare.subagents.runtime_delivery import (
    compose_stock_comparison_delivery,
    compose_uzi_native_delivery,
    compose_uzi_portfolio_delivery,
    uzi_review_layers,
)
from domain_packs.finance_ashare.subagents.runtime_evidence import (
    assert_frozen_workflow_identity as _assert_frozen_workflow_identity,
)
from domain_packs.finance_ashare.subagents.runtime_evidence import (
    ensure_requested_snapshot_records,
    normalize_snapshot_record,
    snapshot_artifact_content,
)
from domain_packs.finance_ashare.subagents.runtime_evidence import (
    snapshot_context as _snapshot_context,
)
from domain_packs.finance_ashare.subagents.runtime_funds import (
    analyze_funds,
    collect_fund_snapshot,
    compose_fund_report,
)
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    artifact_content,
    collection_research_profile,
    latest_artifact,
    node_inputs,
    normalize_query,
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
    requested_snapshot_types,
    unique_source_refs,
)
from domain_packs.finance_ashare.subagents.runtime_review import (
    collect_distillation_sources,
    compose_distillation_report,
    compose_thesis_review_report,
    distill_kol_logic,
    review_distillation,
    review_thesis,
)
from domain_packs.finance_ashare.subagents.runtime_screening import (
    compose_screening_report,
    compose_sector_report,
    research_sector,
    screen_stocks,
)
from domain_packs.finance_ashare.subagents.runtime_snapshots import (
    collect_stock_snapshots,
)
from domain_packs.finance_ashare.subagents.uzi_392_analysis import (
    execute_native_analysis,
)
from domain_packs.finance_ashare.subagents.uzi_392_native_commands import (
    execute_panel_only,
    execute_scan_trap,
    execute_segmental_model,
)
from domain_packs.finance_ashare.subagents.uzi_392_native_methods import (
    execute_native_method,
)
from domain_packs.finance_ashare.subagents.uzi_methodology import (
    build_quick_scan,
    select_profile,
)
from domain_packs.finance_ashare.subagents.uzi_portfolio_contract import (
    normalize_portfolio_holdings,
    result_ticker,
    result_ticker_identities,
    ticker_identity,
)
from domain_packs.finance_ashare.tools.snapshot_collector import collect_snapshot_bundle
from research_system.adapters.vendors.akshare_utils import coerce_numeric
from research_system.common.numbers import parse_float_with_missing_zero
from research_system.market_data.report_inputs import (
    ReportInputError,
    validate_bundle_only_input,
)
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
    GateEvaluationContext,
    GraphExecutionError,
)
from research_system.schemas.artifacts import ArtifactDraft
from research_system.schemas.execution_runtime import NodeExecutionOutput

__all__ = [
    "Any",
    "ArtifactBoard",
    "ArtifactDraft",
    "GraphExecutionError",
    "NodeExecutionOutput",
    "ReportInputError",
    "analyze_funds",
    "build_fund_analysis",
    "build_quick_scan",
    "coerce_numeric",
    "collect_distillation_sources",
    "collect_fund_snapshot",
    "collect_snapshot",
    "collect_snapshot_bundle",
    "collection_research_profile",
    "compose_distillation_report",
    "compose_fund_report",
    "compose_screening_report",
    "compose_sector_report",
    "compose_stock_comparison_delivery",
    "compose_thesis_review_report",
    "compose_uzi_native_delivery",
    "compose_uzi_portfolio_delivery",
    "compose_uzi_quick_scan",
    "date",
    "deepcopy",
    "distill_kol_logic",
    "ensure_requested_snapshot_records",
    "evaluate_methodology_quality_gate",
    "evaluate_research_safety_gate",
    "evaluate_uzi_native_report_gate",
    "execute_native_analysis",
    "execute_native_method",
    "execute_panel_only",
    "execute_scan_trap",
    "execute_segmental_model",
    "execute_uzi_command_panel_only",
    "execute_uzi_command_scan_trap",
    "execute_uzi_command_segmental_model",
    "execute_uzi_native_accretion_dilution",
    "execute_uzi_native_ai_readiness",
    "execute_uzi_native_catalyst_calendar",
    "execute_uzi_native_comps",
    "execute_uzi_native_dcf",
    "execute_uzi_native_dd_checklist",
    "execute_uzi_native_earnings_preview",
    "execute_uzi_native_earnings_review",
    "execute_uzi_native_full_analysis",
    "execute_uzi_native_holding_rebalance",
    "execute_uzi_native_ic_memo",
    "execute_uzi_native_initiation_report",
    "execute_uzi_native_model_update",
    "execute_uzi_native_morning_note",
    "execute_uzi_native_porter_bcg",
    "execute_uzi_native_portfolio_rebalance",
    "execute_uzi_native_quantitative_screen",
    "execute_uzi_native_quick_lbo",
    "execute_uzi_native_returns_attribution",
    "execute_uzi_native_sector_review",
    "execute_uzi_native_thesis_tracker",
    "execute_uzi_native_three_statement",
    "execute_uzi_native_unit_economics",
    "execute_uzi_native_value_creation_plan",
    "json",
    "normalize_portfolio_holdings",
    "normalize_query",
    "normalize_snapshot_record",
    "parse_float_with_missing_zero",
    "re",
    "record_runtime_failure",
    "requested_snapshot_types",
    "research_sector",
    "result_ticker",
    "result_ticker_identities",
    "review_distillation",
    "review_thesis",
    "screen_stocks",
    "select_evidence",
    "select_profile",
    "snapshot_artifact_content",
    "ticker_identity",
    "uzi_review_layers",
    "validate_bundle_only_input",
]


_snapshot_artifact_source_refs = runtime_evidence.snapshot_artifact_source_refs
_snapshot_quality_reasons = runtime_evidence.snapshot_quality_reasons


def collect_snapshot(context: PackContext) -> NodeExecutionOutput:
    return collect_stock_snapshots(context, _assert_frozen_workflow_identity)


def select_evidence(context: PackContext) -> ArtifactDraft:
    rows, symbols, query, source_refs, parent_ids = _snapshot_context(context)
    return ArtifactDraft(
        artifact_type="evidence_set",
        content={"items": rows, "symbols": symbols, "query": query},
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=0.8 if rows else 0.0,
    )


def compose_uzi_quick_scan(context: PackContext) -> ArtifactDraft:
    rows, symbols, _query, source_refs, parent_ids = _snapshot_context(context)
    content = build_quick_scan(rows, symbols)
    return ArtifactDraft(
        artifact_type="quick_scan",
        content=content,
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=cast(float, content["confidence"]),
        risk_flags=cast(list[str], content["risk_flags"]),
        metadata={
            "quality_status": content.get("quality_status"),
            "methodology_version": content.get("methodology_version"),
            "source_commit": content.get("source_commit"),
            "output_format": "markdown",
        },
    )


def _frozen_quant_auxiliary_inputs(
    context: PackContext,
) -> dict[str, dict[str, object]] | None:
    """Read only the artifact-backed frozen recording, never current evidence."""

    inputs = node_inputs(context)
    request_artifact = latest_artifact(context, "user_request")
    request = artifact_content(request_artifact) if request_artifact is not None else {}
    manifest = parse_section(
        request.get("report_data_manifest") or inputs.get("report_data_manifest")
    )
    if not parse_section(manifest.get("workflow_pins")).get(
        "native_quant_auxiliary_version"
    ):
        return None
    result: dict[str, dict[str, object]] = {}
    for item in cast(list[Mapping[str, object]], parse_values(manifest.get("items"))):
        binding = parse_section(item.get("context")).get("native_quant_auxiliary")
        recording = item.get("native_quant_auxiliary_recording")
        symbol = str(item.get("symbol") or "").strip()
        if (
            not symbol
            or not isinstance(binding, dict)
            or not isinstance(recording, dict)
        ):
            raise ReportInputError(
                "native_quant_binding_missing",
                "冻结辅助输入缺失，需创建数据修订；报告不能临时补取",
            )
        if symbol in result:
            raise ReportInputError(
                "native_quant_binding_ambiguous", "同一股票存在多个辅助输入绑定"
            )
        result[symbol] = {"binding": binding, "recording": recording}
    return result


class _NativeServices(TypedDict):
    llm_provider: object
    cancellation: Event | None
    deadline_at: float | None


def _native_services(context: PackContext) -> _NativeServices:
    if isinstance(context, ExecutionNodeContext):
        return _NativeServices(
            llm_provider=context.llm_provider,
            cancellation=context.cancellation,
            deadline_at=context.deadline_at,
        )
    # Direct pack invocations may supply only a subset of graph execution services.
    return _NativeServices(
        llm_provider=getattr(context, "llm_provider", None),
        cancellation=getattr(context, "cancellation", None),
        deadline_at=getattr(context, "deadline_at", None),
    )


def _progress_callback(context: PackContext) -> Callable[[Mapping[str, Any]], None]:
    # Standalone clients can omit the graph progress service.
    if isinstance(context, ExecutionNodeContext):
        progress_emitter = context.progress_emitter
    else:
        external = getattr(context, "progress_emitter", None)
        progress_emitter = external if callable(external) else None
    highest_progress = 0

    def emit_progress(progress: Mapping[str, Any]) -> None:
        nonlocal highest_progress
        if progress_emitter is None:
            return
        requested_percent = max(0, min(99, int(progress.get("progress_percent") or 0)))
        if progress.get("stage") == "analysis_cycle":
            # A new stock/recovery cycle has its own validated-stage ledger.
            # Do not keep a previous cycle's 90% while repeating its research.
            highest_progress = requested_percent
        highest_progress = max(highest_progress, requested_percent)
        progress_emitter(
            {
                "node_id": context.node.node_id,
                "phase": "uzi_native_analysis",
                "status": "running",
                "progress_source": "runtime",
                "current_action": str(
                    progress.get("current_action") or "正在执行 UZI 结构化分析"
                ),
                "next_action": str(
                    progress.get("next_action") or "继续重算并执行机械自审"
                ),
                "progress_percent": highest_progress,
                "stage_index": progress.get("stage_index"),
                "stage_total": progress.get("stage_total"),
                "completed_stages": progress.get("completed_stages"),
                "stage_phase": progress.get("stage_phase"),
                **{
                    key: progress[key]
                    for key in (
                        "progress_scope",
                        "workflow_phase",
                        "workflow_completed_stages",
                        "workflow_total_stages",
                    )
                    if key in progress
                },
                "uzi_stage": progress.get("stage"),
                "analysis_cycle": progress.get("cycle"),
                "request_phase": progress.get("request_phase"),
                "request_attempt": progress.get("request_attempt"),
                "request_timing": progress.get("request_timing"),
                "cache_hit": progress.get("cache_hit"),
                "cache_reason": progress.get("cache_reason"),
            }
        )

    return emit_progress


def execute_uzi_native_full_analysis(context: PackContext) -> ArtifactDraft:
    # Also guard restored/cached Snapshot nodes before starting model work.
    _assert_frozen_workflow_identity(context)
    rows, symbols, _query, source_refs, parent_ids = _snapshot_context(context)
    inputs = node_inputs(context)
    profile = select_profile(inputs)
    normalized = latest_artifact(context, "normalized_query")
    holding_context = (
        dict(parse_section(artifact_content(normalized).get("holding_context")))
        if normalized is not None
        else {}
    )
    bundle = latest_artifact(context, "stock_snapshot_bundle")
    recovery_history: list[dict[str, object]] = []
    if bundle is not None:
        recovery = dict(parse_section(artifact_content(bundle).get("collection"))).get(
            "uzi_recovery"
        )
        if isinstance(recovery, dict):
            recovery_history = cast(
                list[dict[str, object]], parse_values(recovery.get("attempts"))
            )
        parent_ids = list(dict.fromkeys([*parent_ids, bundle.artifact_id]))
        source_refs = unique_source_refs([*source_refs, *list(bundle.source_refs)])
    emit_progress = _progress_callback(context)
    content = execute_native_analysis(
        rows,
        symbols,
        profile=str(profile.get("selected") or ""),
        school=str(inputs.get("school") or "").strip().upper() or None,
        **_native_services(context),
        recovery_history=recovery_history,
        progress_callback=emit_progress,
        full_agent_workflow=(
            cast(Mapping[str, object], profile["agent_workflow"]).get("mode") == "full"
        ),
        auxiliary_inputs=_frozen_quant_auxiliary_inputs(context),
    )
    content["holding_context"] = holding_context or None
    if normalized is not None:
        parent_ids = list(dict.fromkeys([*parent_ids, normalized.artifact_id]))
        source_refs = unique_source_refs([*source_refs, *list(normalized.source_refs)])
    if holding_context.get("source_fund_artifact_id"):
        source_refs = unique_source_refs(
            [
                *source_refs,
                {
                    "type": "fund_snapshot_artifact",
                    "id": str(holding_context["source_fund_artifact_id"]),
                    "locator": str(holding_context.get("source_fund_run_id") or ""),
                },
            ]
        )
    return _analysis_draft(content, source_refs, parent_ids)


def _analysis_draft(
    content: dict[str, object],
    source_refs: list[dict[str, object]],
    parent_ids: list[str],
) -> ArtifactDraft:
    quality_status = str(content.get("quality_status") or "quality_gate_blocked")
    return ArtifactDraft(
        artifact_type="uzi_native_analysis",
        content=content,
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=(
            0.86
            if quality_status == "available"
            else 0.5
            if quality_status == "degraded"
            else 0.0
        ),
        risk_flags=[
            str(issue.get("issue") or issue.get("dim") or "critical")
            for result in cast(
                list[Mapping[str, object]], parse_values(content.get("results"))
            )
            for issue in parse_records(
                parse_section(result.get("self_review")).get("issues")
            )
            if issue.get("severity") == "critical"
        ],
        metadata={
            "quality_status": content.get("quality_status"),
            "methodology_version": content.get("methodology_version"),
            "source_commit": content.get("source_commit"),
            "report_allowed": content.get("report_allowed"),
        },
    )


def _evaluate_uzi_native_method(context: PackContext, method_id: str) -> ArtifactDraft:
    inputs = node_inputs(context)
    if method_id in {"returns_attribution", "holding_rebalance", "portfolio_rebalance"}:
        query = context.require_artifact("normalized_query")
        native_inputs = {**artifact_content(query), **inputs}
        content = execute_native_method(method_id, [], [], native_inputs)
        source_refs = list(query.source_refs)
        parent_ids = [query.artifact_id]
    else:
        rows, symbols, _query, source_refs, parent_ids = _snapshot_context(context)
        content = execute_native_method(method_id, rows, symbols, inputs)
    quality = str(content.get("quality_status") or "data_gap")
    return ArtifactDraft(
        artifact_type="uzi_native_method_result",
        content=content,
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=0.82
        if quality == "available"
        else 0.5
        if quality == "degraded"
        else 0.0,
        risk_flags=cast(list[str], parse_values(content.get("data_gap"))),
        metadata={
            "quality_status": quality,
            "methodology_version": "3.9.4-source-parity",
            "source_commit": content.get("source_commit"),
            "native_method_id": method_id,
        },
    )


def execute_uzi_native_dcf(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "dcf")


def execute_uzi_native_comps(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "comps")


def execute_uzi_native_three_statement(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "three_statement")


def execute_uzi_native_quick_lbo(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "quick_lbo")


def execute_uzi_native_accretion_dilution(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "accretion_dilution")


def execute_uzi_native_initiation_report(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "initiation_report")


def execute_uzi_native_earnings_review(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "earnings_review")


def execute_uzi_native_catalyst_calendar(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "catalyst_calendar")


def execute_uzi_native_thesis_tracker(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "thesis_tracker")


def execute_uzi_native_morning_note(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "morning_note")


def execute_uzi_native_quantitative_screen(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "quantitative_screen")


def execute_uzi_native_sector_review(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "sector_review")


def execute_uzi_native_ic_memo(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "ic_memo")


def execute_uzi_native_porter_bcg(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "porter_bcg")


def execute_uzi_native_dd_checklist(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "dd_checklist")


def execute_uzi_native_unit_economics(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "unit_economics")


def execute_uzi_native_value_creation_plan(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "value_creation_plan")


def execute_uzi_native_portfolio_rebalance(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "portfolio_rebalance")


def execute_uzi_native_ai_readiness(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "ai_readiness")


def execute_uzi_native_earnings_preview(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "earnings_preview")


def execute_uzi_native_model_update(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "model_update")


def execute_uzi_native_returns_attribution(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "returns_attribution")


def execute_uzi_native_holding_rebalance(context: PackContext) -> ArtifactDraft:
    return _evaluate_uzi_native_method(context, "holding_rebalance")


def _uzi_native_command_artifact(
    *,
    content: dict[str, object],
    source_refs: list[dict[str, object]],
    parent_ids: list[str],
) -> ArtifactDraft:
    quality = str(content.get("quality_status") or "data_gap")
    return ArtifactDraft(
        artifact_type="uzi_native_command_result",
        content=content,
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=0.82
        if quality == "available"
        else 0.5
        if quality == "degraded"
        else 0.0,
        risk_flags=cast(list[str], parse_values(content.get("data_gap"))),
        metadata={
            "quality_status": quality,
            "methodology_version": "3.9.4-source-parity",
            "source_commit": content.get("source_commit"),
            "native_command_id": content.get("command_id"),
            "phase": content.get("phase"),
        },
    )


def execute_uzi_command_panel_only(context: PackContext) -> ArtifactDraft:
    rows, symbols, _query, source_refs, parent_ids = _snapshot_context(context)
    return _uzi_native_command_artifact(
        content=execute_panel_only(rows, symbols),
        source_refs=source_refs,
        parent_ids=parent_ids,
    )


def execute_uzi_command_scan_trap(context: PackContext) -> ArtifactDraft:
    rows, symbols, query, source_refs, parent_ids = _snapshot_context(context)
    return _uzi_native_command_artifact(
        content=execute_scan_trap(rows, symbols, query=query),
        source_refs=source_refs,
        parent_ids=parent_ids,
    )


def execute_uzi_command_segmental_model(context: PackContext) -> ArtifactDraft:
    rows, symbols, _query, source_refs, parent_ids = _snapshot_context(context)
    return _uzi_native_command_artifact(
        content=execute_segmental_model(rows, symbols, node_inputs(context)),
        source_refs=source_refs,
        parent_ids=parent_ids,
    )


def evaluate_research_safety_gate(context: GateEvaluationContext) -> dict[str, object]:
    reasons: list[str] = []
    if not context.artifact.source_refs:
        reasons.append("research report has no source references")
    if "critical_data_gap" in context.artifact.risk_flags:
        reasons.append("critical financial input is missing")
    return {
        "verdict": "fail" if reasons else "pass",
        "reason": "; ".join(reasons)
        if reasons
        else "research delivery passed source and safety checks",
        "evidence_refs": list(context.artifact.source_refs),
        "score": float(context.artifact.confidence or 0.0),
    }


def evaluate_uzi_native_report_gate(
    context: GateEvaluationContext,
) -> dict[str, object]:
    """Fail closed when a native UZI report still has any critical issue."""

    content = (
        context.artifact.content
        if isinstance(context, GateEvaluationContext)
        else parse_mapping(context.artifact.content)
    )
    if content.get("delivery_type") not in {
        "uzi_native_3_9_4",
        "uzi_versus_3_9_4",
        "uzi_portfolio_3_9_4",
    }:
        return {
            "verdict": "pass",
            "reason": "not a native UZI analyze-stock delivery",
            "evidence_refs": list(context.artifact.source_refs),
            "score": float(context.artifact.confidence or 0.0),
        }
    critical = int(content.get("critical_count") or 0)
    allowed = content.get("report_allowed") is True
    if not allowed or critical:
        return {
            "verdict": "fail",
            "reason": f"UZI native 关键质量门禁已阻止报告导出（critical_count={critical}）",
            "evidence_refs": list(context.artifact.source_refs),
            "score": 0.0,
        }
    return {
        "verdict": "pass",
        "reason": "UZI native self-review passed with critical_count=0",
        "evidence_refs": list(context.artifact.source_refs),
        "score": float(context.artifact.confidence or 0.0),
    }


def evaluate_methodology_quality_gate(
    context: GateEvaluationContext,
) -> dict[str, object]:
    """Validate method output quality without turning a data gap into a fact."""

    content = (
        context.artifact.content
        if isinstance(context, GateEvaluationContext)
        else parse_mapping(context.artifact.content)
    )
    quality = (
        str(
            content.get("quality_status")
            or context.artifact.metadata.get("quality_status")
            or "available"
        )
        .strip()
        .lower()
    )
    if quality not in {"available", "degraded", "data_gap", "assumption_only"}:
        quality = "degraded" if parse_values(content.get("data_gap")) else "available"
    allowed = {
        str(item).strip().lower()
        for item in list(
            context.config.get("allowed_quality_statuses") or ["available"]
        )
    }
    reasons: list[str] = []
    if quality not in allowed:
        reasons.append(
            f"quality status {quality} is not allowed by the method contract"
        )
    if (
        bool(context.config.get("require_source_refs", True))
        and not context.artifact.source_refs
    ):
        reasons.append("method artifact has no source references")
    contract = content.get("method_input_contract")
    if isinstance(contract, dict) and contract.get("status") == "data_gap":
        missing = ", ".join(
            str(item) for item in parse_values(contract.get("missing_fields"))[:6]
        )
        if "data_gap" not in allowed:
            reasons.append(
                f"required method inputs are missing: {missing or 'unspecified'}"
            )
    if reasons:
        return {
            "verdict": "fail",
            "reason": "; ".join(reasons),
            "evidence_refs": list(context.artifact.source_refs),
            "score": float(context.artifact.confidence or 0.0),
        }
    qualifier = {
        "available": "method output passed with complete declared inputs",
        "degraded": "method output passed with explicit degraded inputs",
        "assumption_only": "method output passed as an explicit assumption-only view",
        "data_gap": "method output passed as an explicit data-gap delivery",
    }[quality]
    return {
        "verdict": "pass",
        "reason": qualifier,
        "evidence_refs": list(context.artifact.source_refs),
        "score": float(context.artifact.confidence or 0.0),
    }
