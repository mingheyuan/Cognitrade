"""Project scoped capital-flow observations without discarding native evidence."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from research_system.common.records import parse_optional_mapping, parse_record

from ..quality import missing_dimension_value
from . import (
    RecoverySource,
    attach_recovery_receipt,
    build_recovery_receipt,
    find_future_dated_paths,
    parse_recovery_date,
    parse_recovery_facts,
    reject_historical_recovery,
)

_RECOVERED_FIELDS = (
    "symbol",
    "normalized_symbol",
    "latest_flow",
    "recent_flows",
    "main_fund_flow_20d",
    "main_20d",
    "main_5d",
    "main_flow_coverage",
    "main_flow_rank",
    "main_flow_rank_status",
    "money_flow",
    "northbound",
    "margin",
    "margin_recent",
    "margin_trend",
    "margin_trend_details",
    "margin_coverage",
    "holder_count_history",
    "holder_count_quarterly",
    "holder_count_coverage",
    "shareholder_counts",
    "holders_trend",
    "holders_trend_basis",
    "institutional_history",
    "institutional_fund_holdings",
    "capital_flow_coverage",
    "query_window",
    "northbound_top10",
    "northbound_custody_holdings",
    "top10_float_holders",
    "block_trades_recent",
    "unlock_recent",
    "unlock_announced_schedule",
)


def _parse_source(recovery: Mapping[str, Any]) -> RecoverySource:
    # Capital-flow sources also accept legacy key/value pairs.
    source = parse_record(recovery.get("source"))
    provider = str(
        source.get("provider_id") or source.get("source_id") or "capital_flow_fallback"
    )
    return RecoverySource(source, provider)


def _parse_trace(
    snapshot: Mapping[str, Any], recovery: Mapping[str, Any]
) -> list[object]:
    return [
        *(snapshot.get("source_trace") or []),
        *(recovery.get("source_trace") or []),
    ]


def _parse_field_sources(
    snapshot: Mapping[str, Any],
    recovery: Mapping[str, Any],
    observations: Mapping[str, object],
    provider_id: str,
) -> dict[str, object]:
    previous = parse_record(snapshot.get("field_sources"))
    supplied = recovery.get("field_sources") or {}
    return {
        **previous,
        **{field: supplied.get(field, provider_id) for field in observations},
        **{
            path: source
            for path, source in supplied.items()
            if path.split(".")[0] in _RECOVERED_FIELDS
        },
    }


def _parse_historical_rejection(
    facts: Mapping[str, object], as_of_date: date
) -> str | None:
    if facts.get("source_mode") == "quote_snapshot_fallback":
        return "quote_snapshot_fallback_not_pit_safe"
    violations = find_future_dated_paths(facts, as_of_date)
    if violations:
        return f"future_dated_field:{violations[0]}"
    window = parse_optional_mapping(facts.get("query_window"))
    if window is None:
        return "missing_historical_query_window"
    end = parse_recovery_date(window.get("end"))
    if end is None or end > as_of_date:
        return "query_window_end_invalid_or_future"
    return None


def _parse_capital_facts(
    snapshot: Mapping[str, Any],
    observations: Mapping[str, object],
    source: RecoverySource,
    symbol: str,
) -> tuple[dict[str, object], bool]:
    facts = parse_record(snapshot.get("facts"))
    facts.update(observations)
    facts["availability"] = "available"
    raw = facts.get("_uzi_raw_result")
    data = raw.get("data") if isinstance(raw, dict) else None
    has_native = isinstance(data, dict) and bool(data)
    if not has_native:
        # Scoped queries start from a skipped envelope. Persist the observations
        # and keep the original skip reason separately for audit.
        facts["_uzi_recovery_original_result"] = raw
        facts["_uzi_raw_result"] = {
            "ticker": symbol,
            "data": observations,
            "source": source.provider_id,
            "_source": source.metadata,
            "fallback": True,
        }
    return facts, has_native


def _merge_capital_observations(
    snapshot: Mapping[str, object],
    recovery: Mapping[str, object],
    observations: Mapping[str, object],
    source: RecoverySource,
    symbol: str,
) -> dict[str, object]:
    facts, has_native = _parse_capital_facts(snapshot, observations, source, symbol)
    return {
        **snapshot,
        "facts": facts,
        **(
            {"source": source.metadata, "primary_source": source.metadata}
            if not has_native
            else {}
        ),
        "quality_status": "available" if has_native else "degraded",
        "degraded": not has_native,
        "degrade_reason": None
        if has_native
        else "uzi_capital_flow_observations_recovered",
        "missing_fields": [] if has_native else ["capital_flow.uzi_extended_fields"],
        "fallback_applied": True,
        "fallback_sources": [source.metadata] if source.metadata else [],
        "field_sources": _parse_field_sources(
            snapshot, recovery, observations, source.provider_id
        ),
        "source_trace": _parse_trace(snapshot, recovery),
    }


def recover_capital_flow_snapshot(
    *,
    snapshot: Mapping[str, object],
    symbol: str,
    recovery: Mapping[str, object],
    as_of_date: date | None,
) -> dict[str, object]:
    facts = parse_recovery_facts(recovery)
    source = _parse_source(recovery)
    if str(facts.get("availability")).lower() != "available":
        if as_of_date is None:
            return {**snapshot, "source_trace": _parse_trace(snapshot, recovery)}
        return reject_historical_recovery(
            snapshot,
            dimension="12_capital_flow",
            as_of_date=as_of_date,
            rejection_reason="recovery_unavailable",
            recovery=recovery,
            provider_id=source.provider_id,
        )
    if as_of_date is not None:
        reason = _parse_historical_rejection(facts, as_of_date)
        if reason is not None:
            return reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason=reason,
                recovery=recovery,
                provider_id=source.provider_id,
            )
    observations = {
        field: facts[field] for field in _RECOVERED_FIELDS if field in facts
    }
    recovered = _merge_capital_observations(
        snapshot, recovery, observations, source, symbol
    )
    if as_of_date is None:
        return recovered
    receipt = build_recovery_receipt(
        status="passed",
        dimension="12_capital_flow",
        as_of_date=as_of_date,
        accepted_fields=[
            key
            for key, value in observations.items()
            if not missing_dimension_value(value)
        ],
        provider_id=source.provider_id,
    )
    return attach_recovery_receipt(recovered, receipt)
