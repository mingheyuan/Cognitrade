from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol, cast

from domain_packs.finance_ashare.subagents.uzi_methodology import (
    select_profile,
)
from domain_packs.finance_ashare.subagents.uzi_portfolio_contract import (
    ticker_identity,
)
from research_system.adapters.vendors.akshare_utils import coerce_numeric
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
    GraphExecutionError,
)
from research_system.schemas.artifacts import ArtifactDraft, ArtifactRecord
from research_system.schemas.core_runtime import CoreToolResult
from research_system.schemas.execution_graph import ExecutionNode


class PackContext(Protocol):
    """Required node interface shared by graph execution and direct pack calls."""

    @property
    def node(self) -> ExecutionNode: ...
    def require_artifact(self, artifact_type: str) -> ArtifactRecord: ...


def node_inputs(context: PackContext) -> dict[str, object]:
    if isinstance(context, ExecutionNodeContext):
        inputs = context.node.inputs
    else:
        # Direct pack callers may use a node with null inputs.
        inputs = context.node.inputs or {}
    return dict(inputs)


def artifact_content(artifact: ArtifactRecord) -> dict[str, Any]:
    # Lightweight callers may supply a partial artifact with null content.
    content = artifact.content
    return dict(content) if content else {}


def context_tool(
    context: PackContext,
) -> Callable[[str, dict[str, object]], CoreToolResult] | None:
    if isinstance(context, ExecutionNodeContext):
        tool: Callable[[str, dict[str, object]], CoreToolResult] | None = (
            context.call_tool
        )
    else:
        # A standalone pack can run without a registered tool service.
        external = getattr(context, "call_tool", None)
        tool = external if callable(external) else None
    return tool


def parse_mapping(value: object) -> dict[str, object]:
    """Read optional JSON objects from historical evidence records."""
    return value if isinstance(value, dict) else {}


def parse_section(value: object) -> Mapping[str, object]:
    """Absent optional feed sections contain no observations. Malformed sections still fail on access."""
    return cast(Mapping[str, object], value) if value else {}


def parse_values(value: object) -> list[object]:
    """Materialize an optional collection in the same order as the source."""
    return list(cast(Iterable[object], value)) if value else []


def index_records(items: list[object]) -> dict[int, dict[str, object]]:
    """Keep original evidence positions even when a legacy row has no usable fields."""
    return {i: item for i, item in enumerate(items) if isinstance(item, dict)}


def parse_records(value: object) -> list[dict[str, object]]:
    return [v for v in parse_values(value) if isinstance(v, dict)]


def context_artifacts(context: PackContext, artifact_type: str) -> list[ArtifactRecord]:
    if isinstance(context, ExecutionNodeContext):
        artifacts = context.artifacts(artifact_type)
    else:
        # A direct context may only implement require_artifact.
        reader = getattr(context, "artifacts", None)
        if callable(reader):
            return list(reader(artifact_type))
        try:
            return [context.require_artifact(artifact_type)]
        except (GraphExecutionError, KeyError) as exc:
            # Single-artifact readers signal absence by raising.
            record_runtime_failure("finance.optional_artifact", exc)
            artifacts = []
    return artifacts


def latest_artifact(context: PackContext, artifact_type: str) -> ArtifactRecord | None:
    items = context_artifacts(context, artifact_type)
    return items[-1] if items else None


def unique_tickers(symbols: list[str]) -> list[str]:
    """Keep presentation spelling while matching only market-aware aliases."""
    result: list[str] = []
    seen: set[str] = set()
    for symbol in symbols:
        identity = ticker_identity(symbol)
        if identity and identity not in seen:
            seen.add(identity)
            result.append(symbol)
    return result


def artifact_confidence(value: object) -> float:
    numeric = coerce_numeric(value)
    return numeric if numeric is not None else 0.2


def required_investment_cycle(inputs: Mapping[str, object]) -> str:
    value = str(inputs.get("investment_cycle") or "").strip()
    if value not in {"short_term", "mid_term", "long_term"}:
        raise ValueError(
            "investment_cycle is required; choose short_term, mid_term or long_term"
        )
    return value


def integer_or_default(value: object, default: int) -> int:
    """Apply a default without mistaking the valid integer zero for absence."""
    if value is None or value == "":
        return default
    return int(cast(str | int | float, value))


def unique_strings(values: object) -> list[str]:
    if not isinstance(values, list):
        values = [values]
    result: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if normalized and normalized not in result:
            result.append(normalized)
    return result


def unique_source_refs(source_refs: Iterable[object]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for source_ref in source_refs:
        if not isinstance(source_ref, dict):
            continue
        source_type = str(source_ref.get("type") or "")
        has_identity = any(source_ref.get(key) for key in ("id", "uri", "locator"))
        # One proof/URL can support several uses and findings. Only identical
        # references are duplicates; never discard differing relation metadata.
        key = json.dumps(source_ref, sort_keys=True, ensure_ascii=False, default=str)
        if source_type and has_identity and key not in seen:
            seen.add(key)
            result.append(source_ref)
    return result


STOCK_CODE_PATTERN = re.compile(r"\b(\d{6})\b")


def _portfolio_options(
    content: Mapping[str, object], inputs: Mapping[str, object]
) -> dict[str, object]:
    def supplied(key: str) -> object:
        item = content.get(key)
        return inputs.get(key) if item is None else item

    def parameters(key: str) -> dict[str, object] | None:
        value = content.get(key) or inputs.get(key)
        if value:
            return dict(cast(Mapping[str, object], value)) or None
        return None

    return {
        "benchmark_return": supplied("benchmark_return"),
        "rebalance_targets": parameters("rebalance_targets"),
        "drift_threshold": content["drift_threshold"]
        if content.get("drift_threshold") is not None
        else inputs.get("drift_threshold", 5.0),
        "fee_model": parameters("fee_model"),
        "asset_class_targets": parameters("asset_class_targets"),
        "requested_methods": unique_strings(
            content.get("requested_methods") or inputs.get("requested_methods")
        ),
        "model_updates": parameters("model_updates"),
        "method_assumptions": parameters("method_assumptions"),
        "holding_context": parameters("holding_context"),
    }


def normalize_query(context: PackContext) -> ArtifactDraft:
    request = context.require_artifact("user_request")
    query = str(
        request.content.get("query") or request.content.get("text") or ""
    ).strip()
    symbols = unique_strings(request.content.get("symbols"))
    inputs = node_inputs(context)
    fund_codes = unique_strings(
        request.content.get("fund_codes")
        or inputs.get("fund_codes")
        or inputs.get("funds")
    )
    portfolio_holdings = parse_values(
        request.content.get("portfolio_holdings") or inputs.get("portfolio_holdings")
    )
    for holding in parse_records(portfolio_holdings):
        ticker = str(holding.get("ticker") or holding.get("symbol") or "").strip()
        if ticker and ticker not in symbols:
            symbols.append(ticker)
    for symbol in STOCK_CODE_PATTERN.findall(query):
        if symbol not in fund_codes and symbol not in symbols:
            symbols.append(symbol)
    return ArtifactDraft(
        artifact_type="normalized_query",
        content={
            "query": query,
            "symbols": symbols,
            "fund_codes": fund_codes,
            "fund_category": str(
                request.content.get("fund_category")
                or inputs.get("fund_category")
                or ""
            ).strip()
            or None,
            "portfolio_holdings": portfolio_holdings,
            "portfolio_name": str(
                request.content.get("portfolio_name")
                or inputs.get("portfolio_name")
                or ""
            ).strip()
            or None,
            **_portfolio_options(request.content, inputs),
        },
        source_refs=list(request.source_refs),
        parent_artifact_ids=[request.artifact_id],
        confidence=1.0,
    )


_UZI_COMMAND_COLLECTION_PROFILES = {
    "quick_scan": "lite",
    "uzi_panel_only": "lite",
    "uzi_initiate": "deep",
    "uzi_ic_memo": "deep",
}


def collection_research_profile(inputs: Mapping[str, object]) -> str | None:
    explicit = str(inputs.get("research_profile") or "").strip().lower()
    if explicit:
        return explicit
    return _UZI_COMMAND_COLLECTION_PROFILES.get(str(inputs.get("intent") or "").strip())


_COMMAND_SNAPSHOTS: dict[str, tuple[str, ...]] = {
    "uzi_panel_only": ("market", "fundamental"),
    "uzi_scan_trap": ("trap",),
    "uzi_segmental_model": (
        "market",
        "fundamental",
        "chain",
        "events",
        "research",
        "moat",
        "policy",
    ),
    "uzi_dcf": ("market", "fundamental"),
    "uzi_comps": ("market", "fundamental", "valuation", "similar_stocks"),
    "uzi_lbo": ("fundamental",),
    "uzi_earnings": ("fundamental", "research"),
    "uzi_catalysts": ("events",),
    "uzi_thesis": ("market", "fundamental", "kline", "valuation"),
    "uzi_screen": (),
    "uzi_dd": (
        "market",
        "fundamental",
        "industry",
        "peers",
        "chain",
        "governance",
        "moat",
        "policy",
        "sentiment",
        "events",
        "trap",
    ),
    "uzi_ai_readiness": (
        "market",
        "fundamental",
        "chain",
        "industry",
        "governance",
        "policy",
        "moat",
        "events",
        "sentiment",
        "trap",
    ),
    "uzi_model_update": ("market", "fundamental", "valuation", "similar_stocks"),
    "uzi_three_statement_method": ("market", "fundamental", "valuation"),
    "uzi_accretion_dilution_method": ("market", "fundamental"),
    "uzi_morning_note_method": (
        "market",
        "valuation",
        "kline",
        "capital_flow",
        "lhb",
        "sentiment",
    ),
    "uzi_sector_review_method": ("market", "industry", "peers", "chain"),
    "uzi_porter_bcg_method": ("market", "industry", "moat"),
    "uzi_unit_economics_method": ("market", "fundamental"),
    "uzi_value_creation_plan_method": ("market", "fundamental", "industry"),
}
_METHOD_SNAPSHOTS: dict[str, tuple[str, ...]] = {
    "ai_readiness": (
        "market",
        "fundamental",
        "chain",
        "industry",
        "governance",
        "policy",
        "moat",
        "events",
        "sentiment",
        "trap",
    ),
    "earnings_preview": ("market", "fundamental", "research", "events", "kline"),
    "model_update": ("market", "fundamental", "valuation", "peers"),
    "three_statement": ("market", "fundamental", "valuation"),
    "quick_lbo": ("fundamental",),
    "lbo": ("fundamental",),
    "accretion_dilution": ("market", "fundamental"),
    "ma_accretion": ("fundamental",),
    "segmental": ("fundamental",),
    "initiation_report": (
        "market",
        "fundamental",
        "chain",
        "industry",
        "events",
        "valuation",
    ),
    "earnings_review": ("fundamental", "research"),
    "catalyst_calendar": ("events",),
    "thesis_tracker": ("market", "fundamental", "kline", "valuation"),
    "morning_note": (
        "market",
        "valuation",
        "kline",
        "capital_flow",
        "lhb",
        "sentiment",
    ),
    "quantitative_screen": ("market", "fundamental", "kline", "valuation", "moat"),
    "sector_review": ("market", "industry", "peers", "chain"),
    "ic_memo": (
        "market",
        "fundamental",
        "chain",
        "industry",
        "events",
        "valuation",
        "governance",
        "trap",
    ),
    "porter_bcg": ("market", "industry", "moat"),
    "dd_checklist": (
        "market",
        "fundamental",
        "industry",
        "peers",
        "chain",
        "governance",
        "moat",
        "policy",
        "sentiment",
        "events",
        "trap",
    ),
    "unit_economics": ("fundamental",),
    "value_creation_plan": ("market", "fundamental", "industry"),
}


def _screen_types(inputs: Mapping[str, object]) -> tuple[str, ...]:
    assumptions = parse_mapping(inputs.get("method_assumptions"))
    screen_assumptions = parse_mapping(assumptions.get("quantitative_screen"))
    screen_style = str(screen_assumptions.get("style") or "quality")
    return {
        "value": ("market", "fundamental", "valuation"),
        "growth": ("fundamental",),
        "quality": ("fundamental", "moat"),
        "gulp": ("market", "fundamental", "kline", "valuation"),
        "short": ("market", "fundamental", "valuation"),
    }.get(screen_style, ("fundamental", "moat"))


def requested_snapshot_types(
    *, inputs: Mapping[str, object], sector: str | None
) -> list[str]:
    intent = str(inputs.get("intent") or "").strip()
    if intent in {
        "stock_check",
        "uzi_analyze_stock",
        "stock_compare",
        "uzi_portfolio_batch",
    }:
        # UZI 3.9.4's root v3 path always collects the complete registry.
        # ``snapshot_types`` on these intents is a presentation hint, not a
        # license to starve the native scoring/report stages of dimensions.
        return unique_strings(select_profile(inputs).get("snapshot_types"))
    if intent == "quick_scan":
        # UZI /quick-scan is a fixed four-dimension command, not a profile.
        return ["fundamental", "kline", "valuation", "trap"]
    if intent in {"uzi_initiate", "uzi_ic_memo", "uzi_earnings_preview"}:
        # These commands explicitly require full raw/22-dimensional evidence
        # in the pinned command definitions.
        profile = _UZI_COMMAND_COLLECTION_PROFILES.get(intent, "medium")
        return unique_strings(
            select_profile({"research_profile": profile}).get("snapshot_types")
        )
    if intent == "uzi_screen":
        return list(_screen_types(inputs))
    if intent in _COMMAND_SNAPSHOTS:
        return list(_COMMAND_SNAPSHOTS[intent])
    requested_methods = unique_strings(inputs.get("requested_methods"))
    screen_types = _screen_types(inputs)
    method_required = unique_strings(
        [
            snapshot_type
            for method in requested_methods
            for snapshot_type in (
                screen_types
                if method == "quantitative_screen"
                else _METHOD_SNAPSHOTS.get(method, ())
            )
        ]
    )
    explicit = inputs.get("snapshot_types")
    if isinstance(explicit, list) and explicit:
        return unique_strings([*explicit, *method_required])
    if intent == "sector_research":
        return [
            "sector",
            *(["policy"] if inputs.get("include_policy_snapshot") is not False else []),
        ]
    if intent == "stock_screen":
        return (
            ["sector", "market", "fundamental", "notice"]
            if sector
            else ["market", "fundamental", "notice"]
        )
    profile_types = select_profile(inputs).get("snapshot_types")
    selected = (
        cast(Iterable[object], profile_types)
        if profile_types
        else [
            "market",
            "fundamental",
            "notice",
            "capital_flow",
            "sentiment",
            "events",
            "lhb",
        ]
    )
    return unique_strings([*selected, *method_required])
