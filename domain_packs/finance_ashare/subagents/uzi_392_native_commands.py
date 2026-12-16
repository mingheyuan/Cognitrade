"""Pinned UZI command boundaries that are not single native-method calls."""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from typing import NotRequired, TypedDict, cast

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
    Uzi392FetcherRuntime,
    uzi_snapshot_scoring_scope,
)

_PROMOTION_CONTEXT = ("朋友推荐", "群里说", "老师带", "内幕消息", "直播间", "跟单")


class _Dimension(TypedDict):
    data: dict[str, object]
    error: NotRequired[object]


class _CommandRow(TypedDict):
    symbol: str
    result: dict[str, object] | None
    data_gap: list[str]


def execute_panel_only(snapshot_rows: Sequence[object], symbols: list[str]) -> dict[str, object]:
    _initialize()
    results: list[_CommandRow] = []
    for symbol in symbols:
        raw = build_uzi_raw(snapshot_rows, symbol)
        gaps = _required_dimension_gaps(raw, ("0_basic", "1_financials"))
        if gaps:
            results.append({"symbol": symbol, "result": None, "data_gap": gaps})
            continue
        score_fns = importlib.import_module("lib.pipeline.score_fns")
        with uzi_snapshot_scoring_scope():
            dimensions = score_fns.score_dimensions(raw)
            panel = score_fns.generate_panel(dimensions, raw)
            synthesis = score_fns.generate_synthesis(raw, dimensions, panel)
        results.append(
            {
                "symbol": symbol,
                "result": {
                    "dimensions": dimensions,
                    "panel": panel,
                    "synthesis": synthesis,
                },
                "data_gap": [],
            }
        )
    return _command_envelope("panel-only", results, phase="complete")


def execute_scan_trap(
    snapshot_rows: Sequence[object],
    symbols: list[str],
    *,
    query: str,
) -> dict[str, object]:
    results: list[_CommandRow] = []
    promotion_context = [marker for marker in _PROMOTION_CONTEXT if marker in query]
    for symbol in symbols:
        raw = build_uzi_raw(snapshot_rows, symbol)
        dimensions = cast(Mapping[str, _Dimension], raw["dimensions"])
        trap = dimensions.get("18_trap")
        if trap is None:
            results.append(
                {"symbol": symbol, "result": None, "data_gap": ["dimension_missing:18_trap"]}
            )
            continue
        data = trap["data"]
        evidence = _parse_search_evidence(data.get("snippets"))
        if trap.get("error") or not data:
            results.append(
                {"symbol": symbol, "result": None, "data_gap": ["dimension_missing:18_trap"]}
            )
            continue
        if not evidence:
            results.append(
                {"symbol": symbol, "result": None, "data_gap": ["trap_search_evidence_missing"]}
            )
            continue
        base_result = dict(data)
        adjusted_result = _escalate_trap_level(base_result, promotion_context)
        results.append(
            {
                "symbol": symbol,
                "result": {
                    "base_result": base_result,
                    "command_result": adjusted_result,
                    "promotion_context": promotion_context,
                },
                "data_gap": [],
            }
        )
    return _command_envelope("scan-trap", results, phase="complete")


def _parse_search_evidence(snippets: object) -> list[Mapping[str, object]]:
    sources = cast(Mapping[str, object], snippets or {})
    return [
        row
        for values in sources.values()
        if isinstance(values, list)
        for row in values
        if isinstance(row, dict)
        and any(str(row.get(key) or "").strip() for key in ("title", "body", "url"))
    ]


def _parse_segmental_model(inputs: Mapping[str, object] | None) -> dict[str, object]:
    supplied = inputs.get("segmental_model") if inputs else None
    return dict(cast(Mapping[str, object], supplied or {}))


def execute_segmental_model(
    snapshot_rows: Sequence[object],
    symbols: list[str],
    inputs: Mapping[str, object] | None = None,
) -> dict[str, object]:
    _initialize()
    segmental = importlib.import_module("lib.segmental_model")
    supplied = _parse_segmental_model(inputs)
    results: list[_CommandRow] = []
    for symbol in symbols:
        raw = build_uzi_raw(snapshot_rows, symbol)
        gaps = _required_dimension_gaps(raw, ("0_basic", "1_financials", "5_chain"))
        if gaps:
            results.append({"symbol": symbol, "result": None, "data_gap": gaps})
            continue
        skeleton_object = segmental.discover_segments(raw)
        skeleton = skeleton_object.to_dict()
        markdown = segmental.render_skeleton_markdown(skeleton_object)
        if not supplied:
            results.append(
                {
                    "symbol": symbol,
                    "result": {
                        "phase": "discovery",
                        "skeleton": skeleton,
                        "markdown": markdown,
                        "validation": None,
                    },
                    "data_gap": ["segmental_model_assumptions_required"],
                }
            )
            continue
        validation = segmental.validate_model(supplied, raw)
        passed = validation.get("passed")
        results.append(
            {
                "symbol": symbol,
                "result": {
                    "phase": "validated" if passed else "validation_failed",
                    "skeleton": skeleton,
                    "markdown": markdown,
                    "filled_model": supplied,
                    "validation": validation,
                },
                "data_gap": [] if passed else ["segmental_model_validation_failed"],
            }
        )
    phase = "validated" if supplied else "awaiting_assumptions"
    return _command_envelope("segmental-model", results, phase=phase)


def _command_envelope(command_id: str, results: list[_CommandRow], *, phase: str) -> dict[str, object]:
    gaps = list(
        dict.fromkeys(
            f"{row['symbol'] or 'unknown'}:{gap}" for row in results for gap in row["data_gap"]
        )
    )
    complete = all(row["result"] is not None and not row["data_gap"] for row in results)
    return {
        "command_id": command_id,
        "source_commit": UZI_SOURCE_COMMIT,
        "implementation": "vendored_uzi_3_9_2_command_boundary",
        "phase": phase,
        "results": results,
        "quality_status": "available"
        if results and complete
        else "degraded"
        if any(row["result"] for row in results)
        else "data_gap",
        "data_gap": gaps or ([] if results else ["target_missing"]),
    }


def _required_dimension_gaps(raw: dict[str, object], dimensions: tuple[str, ...]) -> list[str]:
    # Assembly guarantees a data dictionary even for a dimension excluded from scoring.
    values = cast(Mapping[str, _Dimension], raw["dimensions"])
    return [
        f"dimension_missing:{dimension}"
        for dimension in dimensions
        if (value := values.get(dimension)) is None or value.get("error") or not value["data"]
    ]


def _escalate_trap_level(base: dict[str, object], context: list[str]) -> dict[str, object]:
    result = dict(base)
    if not context:
        return result
    levels = ["🟢 安全", "🟡 注意", "🟠 警惕", "🔴 高度可疑"]
    current = str(result.get("trap_level") or "")
    if current in levels:
        result["trap_level"] = levels[min(levels.index(current) + 1, len(levels) - 1)]
    result["context_escalated"] = True
    result["context_reason"] = f"用户描述包含高风险推广语境：{'、'.join(context)}"
    return result


def _initialize() -> None:
    from pathlib import Path

    Uzi392FetcherRuntime(workspace_root=Path(__file__).resolve().parents[3] / "workspace")


__all__ = ["execute_panel_only", "execute_scan_trap", "execute_segmental_model"]
