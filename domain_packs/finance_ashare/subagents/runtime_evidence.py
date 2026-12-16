from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date
from typing import Any

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    artifact_content,
    context_artifacts,
    node_inputs,
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
    unique_source_refs,
    unique_strings,
    unique_tickers,
)
from domain_packs.finance_ashare.subagents.uzi_portfolio_contract import (
    ticker_identity,
)
from research_system.market_data.report_inputs import (
    ReportInputError,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)


def snapshot_quality(snapshot: dict[str, object]) -> str:
    facts = parse_mapping(snapshot.get("facts"))
    quality = (
        str(
            snapshot.get("quality_status")
            or snapshot.get("status")
            or facts.get("availability")
            or ""
        )
        .strip()
        .lower()
    )
    if quality not in {"available", "degraded", "data_gap", "assumption_only"}:
        quality = "degraded" if snapshot.get("degraded") else "available"
    if snapshot.get("degraded") and quality == "available":
        quality = "degraded"
    return quality


def normalize_snapshot_record(snapshot: dict[str, object]) -> dict[str, object]:
    normalized = dict(snapshot)
    quality = snapshot_quality(normalized)
    normalized["quality_status"] = quality
    if quality in {"degraded", "data_gap"}:
        normalized["degraded"] = True
    normalized.setdefault("degrade_reasons", snapshot_quality_reasons(normalized))
    normalized.setdefault("data_period", normalized.get("snapshot_date"))
    return normalized


def snapshot_quality_reasons(snapshot: dict[str, object]) -> list[str]:
    facts = parse_mapping(snapshot.get("facts"))
    query_manifest = parse_mapping(snapshot.get("query_manifest"))
    degradation = parse_mapping(query_manifest.get("degradation"))
    values = [
        *parse_values(snapshot.get("degrade_reasons")),
        snapshot.get("degrade_reason"),
        *parse_values(facts.get("data_gap")),
        degradation.get("reason_code"),
        degradation.get("message"),
    ]
    reasons: list[str] = []
    for value in values:
        if value is None:
            continue
        reason = str(value).strip()
        if reason and reason not in reasons:
            reasons.append(reason)
    return reasons


def ensure_requested_snapshot_records(
    snapshots: list[dict[str, object]],
    *,
    requested_types: list[str],
    symbols: list[str],
    sector: str | None,
    intent: str,
) -> list[dict[str, object]]:
    """Materialize explicit data-gap facts for requested but unavailable inputs."""

    rows = list(snapshots)
    symbol_root_intents = {
        "stock_check",
        "uzi_analyze_stock",
        "stock_compare",
        "uzi_portfolio_batch",
    }

    def is_sector_scoped(snapshot_type: str) -> bool:
        if snapshot_type == "sector":
            return True
        return (
            snapshot_type in {"policy", "macro"} and intent not in symbol_root_intents
        )

    def target_key(snapshot_type: str, row: dict[str, object]) -> str:
        if is_sector_scoped(snapshot_type):
            return str(row.get("sector") or sector or "").strip()
        return ticker_identity(row.get("symbol"))

    for snapshot_type in unique_strings(requested_types):
        sector_scoped = is_sector_scoped(snapshot_type)
        targets: Sequence[str | None] = [None] if sector_scoped else (symbols or [None])
        for symbol in targets:
            expected_target = (
                str(sector or "").strip() if sector_scoped else ticker_identity(symbol)
            )
            if any(
                str(row.get("snapshot_type") or "").strip() == snapshot_type
                and target_key(snapshot_type, row) == expected_target
                for row in rows
            ):
                continue
            rows.append(
                {
                    "snapshot_type": snapshot_type,
                    "symbol": None if sector_scoped else symbol,
                    "sector": sector if sector_scoped else None,
                    "facts": {"availability": "data_gap"},
                    "quality_status": "data_gap",
                    "missing_fields": ["provider_snapshot_missing"],
                    "degrade_reasons": ["provider_snapshot_missing"],
                    "source": {"provider_id": "financial_data_provider"},
                }
            )
    return rows


def snapshot_key(snapshot: dict[str, object]) -> str:
    snapshot_type = str(snapshot.get("snapshot_type") or "snapshot").strip()
    has_symbol = bool(str(snapshot.get("symbol") or "").strip())
    scope = "symbol" if has_symbol else "sector"
    target = str(
        snapshot.get("symbol") if has_symbol else snapshot.get("sector") or "unscoped"
    ).strip()
    return f"{scope}:{target}:{snapshot_type}"


def snapshot_artifact_content(snapshot: dict[str, object]) -> dict[str, object]:
    facts = dict(parse_mapping(snapshot.get("facts")))
    # Sector providers historically returned ``theme`` beside ``facts``.  The
    # independent Snapshot artifact is the analyzer's canonical input, so keep
    # that provider observation inside the schema-backed facts envelope.
    if snapshot.get("theme") is not None and "theme" not in facts:
        facts["theme"] = snapshot.get("theme")
    source = parse_mapping(snapshot.get("source"))
    query_manifest = dict(parse_mapping(snapshot.get("query_manifest")))
    degradation = dict(parse_mapping(query_manifest.get("degradation")))
    snapshot_type = str(snapshot.get("snapshot_type") or "snapshot").strip()
    scope = (
        "symbol"
        if snapshot.get("symbol")
        else (
            "sector"
            if snapshot.get("sector") or snapshot_type in {"sector", "policy", "macro"}
            else "symbol"
        )
    )
    return {
        "snapshot_type": snapshot_type,
        "dimension_id": str(
            snapshot.get("dimension_id") or snapshot.get("dimension") or ""
        )
        or None,
        "scope": scope,
        "symbol": str(snapshot.get("symbol") or "") or None,
        "sector": str(snapshot.get("sector") or "") or None,
        "query": str(snapshot.get("query") or "") or None,
        "snapshot_date": str(snapshot.get("snapshot_date") or "") or None,
        "data_period": str(
            snapshot.get("data_period") or snapshot.get("snapshot_date") or ""
        )
        or None,
        "retrieved_at": str(snapshot.get("retrieved_at") or "") or None,
        "quality_status": snapshot_quality(snapshot),
        "missing_fields": [
            str(item).strip()
            for item in parse_values(snapshot.get("missing_fields"))
            if str(item).strip()
        ],
        "degrade_reasons": snapshot_quality_reasons(snapshot),
        "query_manifest": query_manifest,
        "scoring_policy": {
            "excluded": degradation.get("excluded_from_scoring") is True,
            "reason_code": degradation.get("reason_code"),
            "reason": degradation.get("message"),
        },
        "facts": facts,
        "source": source,
        "source_trace": [
            dict(item) for item in parse_records(snapshot.get("source_trace"))
        ],
        "source_refs": snapshot_artifact_source_refs(snapshot),
    }


def snapshot_artifact_source_refs(
    snapshot: dict[str, object],
) -> list[dict[str, object]]:
    source = parse_mapping(snapshot.get("source"))
    provider = str(
        source.get("provider_id")
        or source.get("source_id")
        or source.get("vendor")
        or snapshot.get("snapshot_type")
        or "finance_pack"
    ).strip()
    identifier = snapshot_key(snapshot)
    # These are already materialized from the exact frozen evidence bindings.
    # Preserve the archived content, hashes and uses; synthetic provenance only
    # supplements them. Never resolve live evidence or download a URL here.
    refs = [deepcopy(ref) for ref in parse_records(snapshot.get("source_refs"))]
    refs.append({"type": "snapshot", "provider": provider, "id": identifier})
    for trace in parse_records(snapshot.get("source_trace")):
        trace_provider = str(
            trace.get("provider_id") or trace.get("source_id") or provider
        ).strip()
        trace_id = str(trace.get("source_id") or trace_provider).strip()
        if not trace_id:
            continue
        refs.append(
            {
                "type": "snapshot_source",
                "provider": trace_provider or provider,
                "id": trace_id,
            }
        )
    return unique_source_refs(refs)


def snapshot_context(
    context: PackContext,
) -> tuple[list[dict[str, object]], list[str], str, list[dict[str, object]], list[str]]:
    """Read the independent Snapshot artifacts used as the shared data plane."""
    artifacts = context_artifacts(context, "snapshot")
    rows: list[dict[str, object]] = []
    source_refs: list[object] = []
    parent_ids: list[str] = []
    query = str(node_inputs(context).get("query") or "")
    symbols: list[str] = []
    for artifact in artifacts:
        content = artifact_content(artifact)
        snapshot_type = str(
            content.get("snapshot_type") or content.get("dimension") or "snapshot"
        ).strip()
        refs = content.get("source_refs")
        sources = (
            list(refs) if isinstance(refs, list) else parse_values(artifact.source_refs)
        )
        row: dict[str, object] = {
            **content,
            "snapshot_type": snapshot_type,
            "quality_status": content.get("quality_status")
            or artifact.metadata.get("quality_status"),
            "source_refs": sources,
        }
        rows.append(row)
        parent_ids.append(artifact.artifact_id)
        source_refs.extend(sources)
        symbol = str(content.get("symbol") or "").strip()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
        if not query:
            query = str(content.get("query") or "")

    symbols = unique_tickers(
        [*symbols, *[str(row.get("symbol") or "") for row in rows]]
    )
    return (
        rows,
        symbols,
        query,
        unique_source_refs(source_refs),
        list(dict.fromkeys(parent_ids)),
    )


def report_evidence_item(item: object, index: int) -> dict[str, object]:
    snapshot = item if isinstance(item, dict) else {"value": item}
    snapshot_type = str(snapshot.get("snapshot_type") or "snapshot")
    symbol = str(snapshot.get("symbol") or "unknown")
    source = parse_mapping(snapshot.get("source"))
    facts = parse_mapping(snapshot.get("facts"))
    degraded = bool(snapshot.get("degraded"))
    return {
        "evidence_id": f"{symbol}-{snapshot_type}-{index + 1}",
        "source_type": snapshot_type,
        "source_name": str(
            source.get("vendor") or source.get("source_id") or "financial_data_provider"
        ),
        "title": f"{symbol} {snapshot_type} snapshot",
        "summary": snapshot_summary(
            symbol=symbol, snapshot_type=snapshot_type, facts=facts, degraded=degraded
        ),
        "published_at": snapshot.get("snapshot_date"),
        "confidence": 0.45 if degraded else 0.8,
        "metadata": {
            "degraded": degraded,
            "degrade_reason": snapshot.get("degrade_reason"),
            "missing_fields": parse_values(snapshot.get("missing_fields")),
            "source_trace": parse_values(snapshot.get("source_trace")),
        },
    }


def snapshot_summary(
    *, symbol: str, snapshot_type: str, facts: Mapping[str, object], degraded: bool
) -> str:
    if degraded:
        return f"{symbol} {snapshot_type} data source was unavailable."
    if snapshot_type == "market":
        overview = parse_mapping(facts.get("market_overview"))
        values = [
            ("price", overview.get("latest_price")),
            ("change", overview.get("pct_change")),
            ("PE(TTM)", overview.get("pe_ttm")),
            ("PB", overview.get("pb")),
        ]
        metrics = [f"{label}={value}" for label, value in values if value is not None]
        return f"{symbol} market snapshot" + (
            f" ({', '.join(metrics)})" if metrics else ""
        )
    if snapshot_type == "fundamental":
        abstract = parse_mapping(facts.get("financial_abstract"))
        return f"{symbol} fundamental snapshot with {len(abstract)} reported financial fields"
    return f"{symbol} {snapshot_type} snapshot"


def assert_frozen_workflow_identity(context: PackContext) -> None:
    """Recheck identity and historical safety before executing cached inputs."""
    requests = context_artifacts(context, "user_request")
    inputs = node_inputs(context)
    request = artifact_content(requests[-1]) if requests else {}
    manifest = request.get("report_data_manifest") or inputs.get("report_data_manifest")
    pins = (
        dict(parse_section(manifest.get("workflow_pins")))
        if isinstance(manifest, dict)
        else {}
    )
    from research_system.market_data.runtime_pins import deployed_workflow_pins

    # The manifest was frozen with the graph deployment’s model settings.
    settings = context.settings if isinstance(context, ExecutionNodeContext) else None
    if (
        all(pins.get(key) for key in ("workflow_commit", "model_id", "prompt_hash"))
        and pins["prompt_hash"] != deployed_workflow_pins(settings)["prompt_hash"]
    ):
        raise ReportInputError(
            "report_workflow_version_mismatch",
            "冻结报告执行版本与当前部署不一致；请使用原运行环境或创建报告修订，不能原地替换输入或复用旧缓存。",
        )
    # Legacy inputs retain compatibility, not a waiver for explicit future
    # prices. Recovery can skip the collector, so guard the fixed input here.

    top_snapshots = parse_records(request.get("snapshots") or inputs.get("snapshots"))
    if isinstance(manifest, dict):
        for item in manifest.get("items", []):
            try:
                as_of = date.fromisoformat(
                    str(
                        parse_section(item.get("bundle")).get("as_of_date")
                        or manifest.get("as_of_date")
                    )
                )
            except (TypeError, ValueError) as exc:
                # Structural manifest validation reports the missing date.
                record_runtime_failure("finance.manifest_date", exc)
            else:
                _check_commodity_inputs(item, top_snapshots, as_of)


def _check_commodity_inputs(
    item: Mapping[str, Any], top_snapshots: list[dict[str, object]], as_of: date
) -> None:
    from research_system.market_data.commodity_pit import (
        commodity_empty_query_errors,
        commodity_fact_date_errors,
    )

    item_rows = item.get("snapshots")
    if not item_rows and top_snapshots:
        item_symbol = str(item.get("symbol") or "").strip().upper()
        item_code = item_symbol.split(".")[0]
        item_rows = [
            row
            for row in top_snapshots
            if str(row.get("symbol") or "").strip().upper().split(".")[0] == item_code
        ]
    if not item_rows:
        return
    for row in item_rows:
        errors = commodity_fact_date_errors(
            row.get("facts") or {},
            dimension=str(row.get("dimension_id") or row.get("snapshot_type") or ""),
            as_of_date=as_of,
        )
        if errors:
            raise ReportInputError(
                "bundle_snapshot_future_price_fact",
                "冻结输入含截止日之后的商品价格事实，必须补采并创建修订，不能恢复旧模型阶段："
                + errors[0],
            )
        if commodity_empty_query_errors(
            row.get("query_manifest") or {},
            dimension=str(row.get("dimension_id") or row.get("snapshot_type") or ""),
            as_of_date=as_of,
        ):
            raise ReportInputError(
                "bundle_snapshot_unproven_empty_result",
                "冻结历史商品空结果没有实际合约查询证明，需补采并创建修订，不能恢复旧模型阶段。",
            )
