"""Select fixed inputs before projecting transport fields or document bodies."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True, slots=True)
class ReportScope:
    rows: list[dict[str, object]]
    symbol: str | None
    target: tuple[str, str, str] | None
    as_of_date: str | date | None
    cutoff_at: str | None


def symbol_identity(value: object) -> tuple[str, str, str] | None:
    from research_system.adapters.vendors.market_router import MarketRouter

    if not value:
        return None
    symbol = str(value).strip().upper()
    if not symbol:
        return None
    route = MarketRouter().classify(symbol=symbol)
    return route.market, route.exchange, str(route.normalized_symbol or symbol)


def parse_report_scope(
    rows: Iterable[object], deep_analysis: Mapping[str, Any]
) -> ReportScope:
    candidates = [row for row in rows if isinstance(row, dict)]
    symbols = {
        symbol_identity(row["symbol"]): row["symbol"]
        for row in candidates
        if row.get("symbol")
    }
    symbol = deep_analysis.get("symbol") or deep_analysis.get("ticker")
    if not symbol and len(symbols) == 1:
        symbol = next(iter(symbols.values()))
    target = symbol_identity(symbol)

    # Unscoped legacy rows can supply local facts but cannot establish ownership.
    scoped = [
        (row, row.get("query_manifest") or {})
        for row in candidates
        if not row.get("symbol")
        or (target is not None and symbol_identity(row["symbol"]) == target)
    ]
    # Date inference includes rows that can subsequently be excluded by PIT.
    dates = {
        str(requested)
        for row, manifest in scoped
        if (requested := manifest.get("requested_as_of_date") or row.get("snapshot_date"))
    }
    as_of = deep_analysis.get("as_of_date") or (next(iter(dates)) if len(dates) == 1 else None)
    selected = [
        (row, manifest)
        for row, manifest in scoped
        if manifest.get("pit_safe") is not False
        and (not as_of or not row.get("snapshot_date") or str(row["snapshot_date"])[:10] <= str(as_of)[:10])
    ]
    cutoffs = {str(value) for _, manifest in selected if (value := manifest.get("cutoff_at"))}
    return ReportScope(
        rows=[row for row, _ in selected],
        symbol=symbol,
        target=target,
        as_of_date=as_of,
        cutoff_at=next(iter(cutoffs)) if len(cutoffs) == 1 else None,
    )
