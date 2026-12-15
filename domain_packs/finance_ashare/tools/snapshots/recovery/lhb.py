"""Reconcile LHB seat records and the separately reported live statistics."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from ..quality import missing_dimension_value
from . import (
    RecoverySource,
    append_recovery_trace,
    attach_recovery_receipt,
    build_recovery_receipt,
    find_future_dated_paths,
    merge_recovered_fields,
    parse_recovery_facts,
    reject_historical_recovery,
    replace_failed_result,
)


def _parse_lhb_fields(recovery_facts: Mapping[str, Any]) -> dict[str, object]:
    detail_records = [
        dict(row)
        for side in ("buy_detail", "sell_detail")
        for row in recovery_facts.get(side) or []
        if isinstance(row, dict)
    ]
    statistic_records = [
        dict(row)
        for row in recovery_facts.get("lhb_statistics") or []
        if isinstance(row, dict)
    ]
    # Preserve both lists in full; stock-level totals cannot replace seat records.
    records = recovery_facts.get("lhb_records", detail_records)
    return {
        "lhb_count_30d": recovery_facts.get("lhb_count_30d"),
        "lhb_records": records,
        "lhb_statistics": statistic_records,
        "latest_lhb_date": recovery_facts.get("latest_lhb_date"),
        "latest_historical_lhb_date": recovery_facts.get("latest_historical_lhb_date"),
        "matched_youzi": recovery_facts.get("matched_youzi") or [],
        "matched_youzi_detail": recovery_facts.get("matched_youzi_detail") or {},
        "matched_youzi_query_status": recovery_facts.get("matched_youzi_query_status"),
        "inst_vs_youzi": recovery_facts.get("inst_vs_youzi"),
        "unclassified_funds": recovery_facts.get("unclassified_funds"),
        "lhb_unique_seat_count": recovery_facts.get("lhb_unique_seat_count"),
        "lhb_count_basis": recovery_facts.get("lhb_count_basis"),
        "buy_top_total": recovery_facts.get("buy_top_total"),
        "sell_top_total": recovery_facts.get("sell_top_total"),
        "browser_evidence": recovery_facts.get("browser_evidence") or {},
        "observation_status": recovery_facts.get("observation_status"),
        "observation_window_days": recovery_facts.get("observation_window_days"),
        "lhb_query_coverage": recovery_facts.get("lhb_query_coverage"),
    }


def _historical_rejection(
    facts: Mapping[str, object],
    projected: Mapping[str, object],
    as_of_date: date,
) -> str | None:
    if projected["lhb_statistics"]:
        return "lhb_statistics_live_only"
    violations = find_future_dated_paths(facts, as_of_date)
    return f"future_dated_field:{violations[0]}" if violations else None


def _record_historical_lhb(
    merged: Mapping[str, Any],
    projected: Mapping[str, object],
    source: RecoverySource,
    symbol: str,
    as_of_date: date,
) -> dict[str, object]:
    facts = merged["facts"]
    swapped = replace_failed_result(
        merged,
        symbol=symbol,
        recovered_data={key: facts[key] for key in projected if key in facts},
        recovery_source=source.metadata,
        recovery_provider_id=source.provider_id,
        always_update_source=True,
    )
    accepted = [
        key
        for key, value in projected.items()
        if not missing_dimension_value(value) or key == "lhb_count_30d"
    ]
    receipt = build_recovery_receipt(
        status="passed",
        dimension="16_lhb",
        as_of_date=as_of_date,
        accepted_fields=accepted,
        provider_id=source.provider_id,
    )
    return attach_recovery_receipt(swapped, receipt)


def recover_lhb_snapshot(
    *,
    snapshot: Mapping[str, object],
    symbol: str,
    recovery: Mapping[str, object],
    as_of_date: date | None,
) -> dict[str, object]:
    facts = parse_recovery_facts(recovery)
    source = RecoverySource.from_provider(recovery, "lhb_fallback")
    if str(facts.get("availability")).lower() != "available":
        if as_of_date is None:
            return append_recovery_trace(snapshot, recovery)
        return reject_historical_recovery(
            snapshot,
            dimension="16_lhb",
            as_of_date=as_of_date,
            rejection_reason="recovery_unavailable",
            recovery=recovery,
            provider_id=source.provider_id,
        )
    projected = _parse_lhb_fields(facts)
    if as_of_date is not None:
        reason = _historical_rejection(facts, projected, as_of_date)
        if reason is not None:
            return reject_historical_recovery(
                snapshot,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason=reason,
                recovery=recovery,
                provider_id=source.provider_id,
            )
    from research_system.market_data.native_field_contracts import (
        native_allowed_empty_fields,
    )

    merged = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_lhb_empty_provider_chain_recovery_applied",
        force_fields={"lhb_count_30d"}
        if facts.get("observation_status") == "verified_non_empty"
        else set(),
        allowed_empty_fields=set(native_allowed_empty_fields("16_lhb", {"raw": facts})),
    )
    if as_of_date is None:
        return merged
    return _record_historical_lhb(merged, projected, source, symbol, as_of_date)
