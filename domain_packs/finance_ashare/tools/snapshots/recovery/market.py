"""Reconcile basic prices with the dated bar and audit omitted live data."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from research_system.common.numbers import parse_finite_float_with_flags
from research_system.common.records import parse_values

from ..quality import missing_dimension_value
from . import (
    RecoverySource,
    append_recovery_trace,
    attach_recovery_receipt,
    build_recovery_receipt,
    find_future_dated_paths,
    merge_recovered_fields,
    parse_bar_rejection,
    parse_native_timeout,
    parse_recovery_date,
    parse_recovery_facts,
    reject_historical_recovery,
    replace_failed_result,
)

_HISTORICAL_UNADJUSTED_DECLARED = frozenset(
    {"", "none", "raw", "unadjusted", "raw_unadjusted"}
)

_OVERVIEW_FIELDS = {
    "security_name": "name",
    "industry": "industry",
    "market_cap": "market_cap_raw",
    "float_market_cap": "circulating_cap_raw",
    "pb": "pb",
    "pe_ttm": "pe_ttm",
    "pe_dynamic": "pe_dynamic",
}
_RAW_FIELDS = (
    "code",
    "name",
    "price",
    "change_pct",
    "open",
    "prev_close",
    "high",
    "low",
    "industry",
    "market_cap_raw",
    "circulating_cap_raw",
    "pb",
    "pe_ttm",
    "pe_dynamic",
)


@dataclass(frozen=True)
class _MarketData:
    overview: Mapping[str, Any]
    history: Mapping[str, Any]
    latest: Mapping[str, object]
    source: RecoverySource

    @classmethod
    def from_provider(
        cls, facts: Mapping[str, object], recovery: Mapping[str, object]
    ) -> _MarketData:
        raw_overview = facts.get("market_overview")
        raw_history = facts.get("market_hist")
        history = dict(raw_history) if isinstance(raw_history, dict) else {}
        latest = history.get("latest_bar")
        return cls(
            dict(raw_overview) if isinstance(raw_overview, dict) else {},
            history,
            dict(latest) if isinstance(latest, dict) else {},
            RecoverySource.from_provider(recovery, "market_fallback"),
        )

    def has_bounded_overview(self) -> bool:
        source_id = str(self.source.metadata.get("source_id"))
        return (
            source_id in {"tushare", "tushare_proxy", "tushare_market"}
            or self.source.provider_id.startswith("tushare")
            or parse_recovery_date(
                self.overview.get("date")
                or self.overview.get("trade_date")
                or self.overview.get("as_of_date")
            )
            is not None
        )


@dataclass(frozen=True)
class _MarketHistory:
    bars: list[object]
    close: float
    adjustment: str


def _parse_market_history(
    data: _MarketData,
    facts: Mapping[str, object],
    day: date,
) -> _MarketHistory | str:
    if (
        str(data.history.get("source_mode") or facts.get("source_mode")).strip()
        == "quote_snapshot_fallback"
    ):
        return "quote_snapshot_fallback_not_pit_safe"
    violations = find_future_dated_paths(
        {
            "market_hist": data.history,
            "market_overview": data.overview,
            "query_window": facts.get("query_window"),
        },
        day,
    )
    if violations:
        return f"future_dated_field:{violations[0]}"
    adjust = data.history.get("adjust")
    if (
        adjust is None
        or str(adjust).strip().lower() not in _HISTORICAL_UNADJUSTED_DECLARED
    ):
        return "market_hist_not_unadjusted"
    bars = parse_values(data.history.get("bars"))
    reason = parse_bar_rejection("market_hist", bars, day)
    if reason is not None:
        return reason
    latest = data.latest
    latest_day = parse_recovery_date(latest.get("date") or latest.get("trade_date"))
    close = parse_finite_float_with_flags(latest.get("close"))
    if latest_day is None or latest_day > day or close is None or close <= 0:
        return "latest_bar_date_or_close_unproven"
    return _MarketHistory(bars, close, str(adjust))


def _project_overview(
    data: _MarketData,
    projected: dict[str, object],
) -> list[dict[str, object]]:
    overview = data.overview
    sanitized: dict[str, object] = {"latest_bar": dict(data.latest)}
    dropped: list[dict[str, object]] = []
    if data.has_bounded_overview():
        for key, field in _OVERVIEW_FIELDS.items():
            value = overview.get(key)
            if not missing_dimension_value(value):
                sanitized[key] = value
                if field != "name" or value:
                    projected[field] = value
    else:
        for key in (*_OVERVIEW_FIELDS, "latest_price", "pct_change", "turnover_rate"):
            if not missing_dimension_value(overview.get(key)):
                dropped.append(
                    {
                        "field": f"market_overview.{key}",
                        "reason": "undated_live_overview_field_dropped",
                    }
                )
        if not missing_dimension_value(data.latest.get("name")):
            sanitized["security_name"] = data.latest.get("name")
    projected["market_overview"] = sanitized
    return dropped


def _parse_historical_fields(
    data: _MarketData,
    history: _MarketHistory,
    symbol: str,
    window: object,
    day: date,
) -> dict[str, object]:
    latest = data.latest
    projected: dict[str, object] = {
        "code": symbol,
        "name": latest.get("name"),
        "price": history.close,
        "change_pct": latest.get("pct_change"),
        "open": latest.get("open"),
        "prev_close": latest.get("pre_close"),
        "high": latest.get("high"),
        "low": latest.get("low"),
        "currency": "CNY",
        "market_hist": {
            "adjust": history.adjustment,
            "bars": history.bars,
            "latest_bar": dict(latest),
            "start_date": data.history.get("start_date"),
            "end_date": data.history.get("end_date"),
        },
    }
    if isinstance(window, dict) and parse_recovery_date(window.get("end")) == day:
        projected["query_window"] = dict(window)
    return projected


def _recover_historical_market(
    snapshot: Mapping[str, object],
    recovery: Mapping[str, object],
    facts: Mapping[str, object],
    data: _MarketData,
    symbol: str,
    day: date,
) -> dict[str, object]:
    history = _parse_market_history(data, facts, day)
    if isinstance(history, str):
        return reject_historical_recovery(
            snapshot,
            dimension="0_basic",
            as_of_date=day,
            rejection_reason=history,
            recovery=recovery,
            provider_id=data.source.provider_id,
        )
    projected = _parse_historical_fields(
        data, history, symbol, facts.get("query_window"), day
    )
    dropped = _project_overview(data, projected)
    merged: Mapping[str, Any] = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_market_historical_pit_recovery_applied",
        force_fields={"code", "price", "market_hist", "market_overview", "currency"},
    )
    merged_facts = merged["facts"]
    raw = {
        key: merged_facts[key]
        for key in _RAW_FIELDS
        if key in merged_facts and not missing_dimension_value(merged_facts[key])
    }
    swapped = replace_failed_result(
        merged,
        symbol=symbol,
        recovered_data=raw,
        recovery_source=data.source.metadata,
        recovery_provider_id=data.source.provider_id,
        always_update_source=True,
    )
    receipt = build_recovery_receipt(
        status="passed",
        dimension="0_basic",
        as_of_date=day,
        accepted_fields=[
            key
            for key, value in projected.items()
            if not missing_dimension_value(value)
        ],
        dropped_fields=dropped,
        provider_id=data.source.provider_id,
    )
    return attach_recovery_receipt(swapped, receipt)


def _parse_live_fields(data: _MarketData) -> dict[str, object]:
    overview, latest_bar = data.overview, data.latest
    spot = overview.get("spot") or {}
    return {
        "name": overview.get("security_name") or latest_bar.get("name"),
        "price": overview.get("latest_price") or latest_bar.get("close"),
        "change_pct": overview.get("pct_change") or latest_bar.get("pct_change"),
        "industry": overview.get("industry"),
        "market_cap_raw": overview.get("market_cap"),
        "circulating_cap_raw": overview.get("float_market_cap"),
        "pb": overview.get("pb"),
        "pe_dynamic": overview.get("pe_dynamic"),
        "open": spot.get("今开") or latest_bar.get("open"),
        "prev_close": spot.get("昨收") or latest_bar.get("pre_close"),
        "high": spot.get("最高") or latest_bar.get("high"),
        "low": spot.get("最低") or latest_bar.get("low"),
    }


def _live_overview(projected: Mapping[str, object]) -> dict[str, object]:
    return {
        "security_name": projected["name"],
        "industry": projected["industry"],
        "latest_price": projected["price"],
        "pct_change": projected["change_pct"],
        "market_cap": projected["market_cap_raw"],
        "float_market_cap": projected["circulating_cap_raw"],
        "pb": projected["pb"],
        "pe_dynamic": projected["pe_dynamic"],
        "latest_bar": {
            "close": projected["price"],
            "pct_change": projected["change_pct"],
            "open": projected["open"],
            "pre_close": projected["prev_close"],
            "high": projected["high"],
            "low": projected["low"],
        },
        "valuation": {
            "pb": projected["pb"],
            "pe_dynamic": projected["pe_dynamic"],
            "market_cap": projected["market_cap_raw"],
        },
    }


def _recover_live_market(
    snapshot: Mapping[str, object],
    recovery: Mapping[str, object],
    data: _MarketData,
    symbol: str,
) -> dict[str, object]:
    projected = _parse_live_fields(data)
    if all(missing_dimension_value(value) for value in projected.values()):
        return append_recovery_trace(snapshot, recovery)
    projected["market_overview"] = _live_overview(projected)
    if data.history:
        projected["market_hist"] = dict(data.history)
    merged = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_market_incomplete_provider_fields_recovered",
        force_fields={"price"},
    )
    if parse_native_timeout(snapshot):
        merged = replace_failed_result(
            merged,
            symbol=symbol,
            recovered_data={
                "code": symbol,
                **{
                    k: v
                    for k, v in projected.items()
                    if k not in {"market_overview", "market_hist"}
                    and not missing_dimension_value(v)
                },
            },
            recovery_source=data.source.metadata,
            recovery_provider_id=data.source.provider_id,
        )
    return merged


def recover_market_snapshot(
    *,
    snapshot: Mapping[str, object],
    symbol: str,
    recovery: Mapping[str, object],
    as_of_date: date | None,
) -> dict[str, object]:
    facts = parse_recovery_facts(recovery)
    if str(facts.get("availability")).lower() != "available":
        if as_of_date is None:
            return append_recovery_trace(snapshot, recovery)
        return reject_historical_recovery(
            snapshot,
            dimension="0_basic",
            as_of_date=as_of_date,
            rejection_reason="recovery_unavailable",
            recovery=recovery,
        )
    data = _MarketData.from_provider(facts, recovery)
    if as_of_date is None:
        return _recover_live_market(snapshot, recovery, data, symbol)
    return _recover_historical_market(
        snapshot, recovery, facts, data, symbol, as_of_date
    )
