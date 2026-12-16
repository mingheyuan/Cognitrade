from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict, cast

from domain_packs.finance_ashare.subagents.runtime_evidence import (
    ensure_requested_snapshot_records,
    normalize_snapshot_record,
    snapshot_artifact_content,
    snapshot_key,
    snapshot_quality,
)
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    artifact_content,
    collection_research_profile,
    context_artifacts,
    context_tool,
    integer_or_default,
    node_inputs,
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
    requested_snapshot_types,
    unique_strings,
    unique_tickers,
)
from domain_packs.finance_ashare.subagents.runtime_review import (
    review_target_artifacts,
    target_symbols,
)
from domain_packs.finance_ashare.tools.snapshot_collector import collect_snapshot_bundle
from research_system.market_data.report_inputs import (
    validate_bundle_only_input,
)
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)
from research_system.schemas.artifacts import ArtifactDraft, ArtifactRecord
from research_system.schemas.execution_runtime import NodeExecutionOutput


@dataclass(frozen=True)
class _StockRequest:
    artifact: ArtifactRecord
    text: str
    inputs: dict[str, object]
    request_content: dict[str, object]
    symbols: list[str]
    intent: str
    sector: str | None
    supplied: list[object]
    frozen: bool
    dimensions: list[str]
    profile: str | None
    governed: bool
    review_run: str | None
    targets: list[ArtifactRecord]


def _parse_stock_request(
    context: PackContext, verify: Callable[[PackContext], None]
) -> _StockRequest:
    query = context.require_artifact("normalized_query")
    query_text = str(query.content.get("query") or "")
    symbols = unique_strings(query.content.get("symbols"))
    inputs = node_inputs(context)
    request_artifacts = context_artifacts(context, "user_request")
    request_content = (
        artifact_content(request_artifacts[-1]) if request_artifacts else {}
    )
    intent = str(inputs.get("intent") or "").strip()
    sector = (
        str(inputs.get("sector") or inputs.get("sector_query") or "").strip() or None
    )
    snapshots = parse_values(
        query.content.get("snapshots")
        or request_content.get("snapshots")
        or inputs.get("snapshots")
    )
    data_source_mode = str(inputs.get("data_source_mode") or "").strip().lower()
    if data_source_mode == "bundle_only":
        verify(context)
        # This is a second, in-graph hard gate.  Even if a caller bypasses API
        # preflight, formal reports can only consume the exact frozen Bundle and
        # can never fall through to ``financial_data_provider``.
        validate_bundle_only_input(
            snapshots=[row for row in snapshots if isinstance(row, dict)],
            manifest=_frozen_object(request_content, inputs, "report_data_manifest"),
            bundle=_frozen_object(request_content, inputs, "market_data_bundle"),
            symbols=symbols,
        )
    requested_types = requested_snapshot_types(inputs=inputs, sector=sector)
    collection_profile = collection_research_profile(inputs)
    governed_tool_path = context_tool(context) is not None
    review_target_run_id = str(inputs.get("review_target_run_id") or "").strip() or None
    target_artifacts = (
        review_target_artifacts(context, review_target_run_id)
        if intent == "review_thesis"
        else []
    )
    if intent == "review_thesis" and not symbols:
        symbols = target_symbols(target_artifacts)
    return _StockRequest(
        query,
        query_text,
        inputs,
        request_content,
        symbols,
        intent,
        sector,
        snapshots,
        data_source_mode == "bundle_only",
        requested_types,
        collection_profile,
        governed_tool_path,
        review_target_run_id,
        target_artifacts,
    )


def _frozen_object(
    request_content: dict[str, object], inputs: dict[str, object], key: str
) -> dict[str, object] | None:
    value = request_content.get(key)
    if not isinstance(value, dict):
        value = inputs.get(key)
    return value if isinstance(value, dict) else None


def _initial_collection(request: _StockRequest) -> dict[str, object]:
    collection: dict[str, object] = {
        "universe_source": "user_supplied" if request.symbols else "unavailable",
        "candidate_count": len(request.symbols),
        "requested_snapshot_types": request.dimensions,
        "collected_snapshot_types": [],
        "enrichment_snapshot_types": [],
        "enrichment_targets": [],
        "degraded": False,
    }
    if request.frozen:
        manifest = dict(
            parse_section(
                request.request_content.get("report_data_manifest")
                or request.inputs.get("report_data_manifest")
            )
        )
        collection.update(
            {
                "data_source_mode": "bundle_only",
                "manifest_id": manifest.get("manifest_id"),
                "manifest_hash": manifest.get("manifest_hash"),
                "as_of_date": manifest.get("as_of_date"),
                "universe_source": "frozen_bundle",
            }
        )
    return collection


class _ProviderArguments(TypedDict):
    query: str
    symbols: list[str]
    snapshot_types: list[str]
    intent: str
    sector: str | None
    candidate_pool_size: int
    enrichment_top_n: int
    skip_enrichment: bool
    research_profile: str | None
    no_resume: bool


def _fetch_snapshots(
    context: PackContext, request: _StockRequest
) -> tuple[dict[str, Any], list[dict[str, object]]]:
    inputs = request.inputs
    provider_arguments: _ProviderArguments = {
        "query": request.text,
        "symbols": request.symbols,
        "snapshot_types": request.dimensions,
        "intent": request.intent,
        "sector": request.sector,
        "candidate_pool_size": integer_or_default(inputs.get("candidate_pool_size"), 8),
        "enrichment_top_n": integer_or_default(inputs.get("enrichment_top_n"), 2),
        "skip_enrichment": bool(inputs.get("skip_enrichment")),
        "research_profile": request.profile,
        "no_resume": bool(inputs.get("no_resume")),
    }
    call_tool = context_tool(context)
    if call_tool is not None:
        tool_result = call_tool("financial_data_provider", dict(provider_arguments))
        if tool_result.status != "completed":
            raise RuntimeError(tool_result.error or "financial_data_provider failed")
        return tool_result.output, list(tool_result.source_refs)
    # Standalone pack callers may not have the graph's cancellation token.
    cancellation = (
        context.cancellation
        if isinstance(context, ExecutionNodeContext)
        else getattr(context, "cancellation", None)
    )
    return dict(
        collect_snapshot_bundle(
            query=request.text,
            symbols=request.symbols,
            snapshot_types=request.dimensions,
            intent=request.intent,
            sector=request.sector,
            candidate_pool_size=provider_arguments["candidate_pool_size"],
            enrichment_top_n=provider_arguments["enrichment_top_n"],
            skip_enrichment=provider_arguments["skip_enrichment"],
            no_resume=provider_arguments["no_resume"],
            cancellation=cancellation,
            research_profile=request.profile,
        )
    ), []


def collect_stock_snapshots(
    context: PackContext, verify: Callable[[PackContext], None]
) -> NodeExecutionOutput:
    request = _parse_stock_request(context, verify)
    symbols = request.symbols
    collection = _initial_collection(request)
    candidate_universe: list[dict[str, object]] = []
    provider_refs: list[dict[str, object]] = []
    raw = request.supplied
    if not raw:
        collected, provider_refs = _fetch_snapshots(context, request)
        raw = parse_values(collected.get("snapshots"))
        symbols = unique_strings([*symbols, *parse_values(collected.get("symbols"))])
        candidate_universe = [
            dict(row) for row in parse_records(collected.get("candidate_universe"))
        ]
        collection = dict(collected.get("collection") or collection)
    snapshots = [
        normalize_snapshot_record(snapshot)
        for snapshot in raw
        if isinstance(snapshot, dict)
    ]
    if request.governed:
        snapshots = ensure_requested_snapshot_records(
            snapshots,
            requested_types=request.dimensions,
            symbols=symbols,
            sector=request.sector,
            intent=request.intent,
        )
    _record_quality(collection, snapshots)
    for snapshot in snapshots:
        symbol = str(snapshot.get("symbol") or "").strip()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    symbols = unique_tickers(symbols)
    if not candidate_universe:
        candidate_universe = _universe_from_snapshots(snapshots, symbols)
    collection["collected_snapshot_types"] = list(
        dict.fromkeys(
            str(s["snapshot_type"]) for s in snapshots if s.get("snapshot_type")
        )
    )
    source_refs = cast(
        list[dict[str, object]],
        parse_values(
            request.request_content.get("source_refs")
            or request.inputs.get("source_refs")
        ),
    )
    if not source_refs:
        source_refs = (
            provider_refs
            or _snapshot_source_refs(snapshots)
            or [{"type": "user_supplied", "id": request.artifact.artifact_id}]
        )
    return _snapshot_output(
        request, symbols, snapshots, collection, candidate_universe, source_refs
    )


def _record_quality(
    collection: dict[str, object], snapshots: list[dict[str, object]]
) -> None:
    quality_counts: dict[str, int] = {}
    for snapshot in snapshots:
        quality = snapshot_quality(snapshot)
        quality_counts[quality] = quality_counts.get(quality, 0) + 1
    if quality_counts.get("available", 0) == 0:
        collection_quality = "data_gap"
    elif any(key in quality_counts for key in ("degraded", "data_gap")):
        collection_quality = "degraded"
    else:
        collection_quality = "available"
    collection["quality_status"] = collection_quality
    collection["quality_counts"] = quality_counts
    collection["degraded"] = collection_quality != "available"


def _snapshot_output(
    request: _StockRequest,
    symbols: list[str],
    snapshots: list[dict[str, object]],
    collection: dict[str, object],
    candidate_universe: list[dict[str, object]],
    source_refs: list[dict[str, object]],
) -> NodeExecutionOutput:
    query = request.artifact
    selected = [s for s in snapshots if s.get("snapshot_type")]
    bundle_content = {
        "query": request.text,
        "symbols": symbols,
        "sector": request.sector,
        "snapshots": snapshots,
        "candidate_universe": candidate_universe,
        "collection": collection,
        "review_target_run_id": request.review_run,
        "review_target_artifact_ids": [
            artifact.artifact_id for artifact in request.targets
        ],
        "snapshot_keys": [snapshot_key(s) for s in selected],
    }
    snapshot_drafts = []
    for snapshot in selected:
        content = snapshot_artifact_content(snapshot)
        quality = content["quality_status"]
        snapshot_drafts.append(
            ArtifactDraft(
                artifact_type="snapshot",
                content=content,
                source_refs=cast(list[dict[str, object]], content["source_refs"])
                or source_refs,
                parent_artifact_ids=[query.artifact_id],
                confidence=0.45 if quality in {"degraded", "data_gap"} else 0.8,
                risk_flags=cast(list[str], content["degrade_reasons"]),
                metadata={
                    "snapshot_type": str(snapshot.get("snapshot_type") or ""),
                    "scope": content["scope"],
                    "quality_status": quality,
                },
            )
        )
    bundle_draft = ArtifactDraft(
        artifact_type="stock_snapshot_bundle",
        content=bundle_content,
        source_refs=source_refs,
        parent_artifact_ids=[query.artifact_id],
        confidence=0.8 if collection["quality_status"] == "available" else 0.45,
        risk_flags=cast(list[str], parse_values(collection.get("degrade_reasons"))),
        metadata={"quality_status": collection["quality_status"]},
    )
    return NodeExecutionOutput(artifacts=[*snapshot_drafts, bundle_draft])


def _universe_from_snapshots(
    snapshots: list[dict[str, object]], symbols: list[str]
) -> list[dict[str, object]]:
    names: dict[str, str] = {}
    for snapshot in snapshots:
        symbol = str(snapshot.get("symbol") or "").strip()
        if not symbol:
            continue
        facts = parse_mapping(snapshot.get("facts"))
        info = parse_mapping(facts.get("info"))
        names[symbol] = str(
            snapshot.get("name")
            or info.get("股票简称")
            or info.get("名称")
            or names.get(symbol)
            or symbol
        )
    return [
        {
            "symbol": symbol,
            "name": names.get(symbol, symbol),
            "source": "snapshot_bundle",
        }
        for symbol in symbols
    ]


def _snapshot_source_refs(
    snapshots: list[dict[str, object]],
) -> list[dict[str, object]]:
    refs: list[dict[str, object]] = []
    seen: set[str] = set()
    for snapshot in snapshots:
        source = parse_mapping(snapshot.get("source"))
        symbol = str(snapshot.get("symbol") or "unknown")
        snapshot_type = str(snapshot.get("snapshot_type") or "snapshot")
        provider = str(
            source.get("provider_id")
            or source.get("source_id")
            or "financial_data_provider"
        )
        reference_id = f"{provider}:{snapshot_type}:{symbol}"
        if reference_id in seen:
            continue
        seen.add(reference_id)
        refs.append({"type": "financial_data_provider", "id": reference_id})
    return refs
