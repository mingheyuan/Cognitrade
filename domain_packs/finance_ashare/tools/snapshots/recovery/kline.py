"""Recover full K-line history while retaining raw and adjusted prices separately."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..pit import calculate_kline_indicators, declared_ohlcv_adjustment
from ..quality import missing_dimension_value
from . import (
    RecoverySource,
    append_recovery_trace,
    attach_recovery_receipt,
    build_recovery_receipt,
    find_future_dated_paths,
    merge_recovered_fields,
    parse_recovery_date,
    parse_recovery_facts,
    reject_historical_recovery,
    replace_failed_result,
)

_MIN_BARS = 260
_INDICATORS = (
    "indicators",
    "stage",
    "ma_align",
    "macd",
    "rsi",
    "ma5",
    "ma20",
    "ma60",
    "ma200",
    "candles_60d",
    "ma20_60d",
    "ma60_60d",
    "close_60d",
    "kline_stats",
    "volume_ratio",
    "price_position",
    "trend_signals",
    "price_change_1m",
    "price_change_3m",
)


@dataclass(frozen=True)
class _Series:
    facts: Mapping[str, Any]
    ohlcv: list[Any]
    history: dict[str, object]
    bars: list[Any]
    uses_ohlcv: bool

    @classmethod
    def from_provider(cls, recovery: Mapping[str, object]) -> _Series:
        facts = parse_recovery_facts(recovery)
        raw = facts.get("ohlcv")
        ohlcv = list(raw) if isinstance(raw, list) else []
        archive = facts.get("history")
        history = dict(archive) if isinstance(archive, dict) else {}
        history_bars = list(history.get("bars") or [])
        uses_ohlcv = len(ohlcv) >= _MIN_BARS
        return cls(
            facts, ohlcv, history, ohlcv if uses_ohlcv else history_bars, uses_ohlcv
        )

    def parse_historical_rejection(self, day: date) -> str | None:
        if str(self.facts.get("availability") or "").lower() not in {"available", ""}:
            return "recovery_unavailable"
        mode = self.history.get("source_mode") or self.facts.get("source_mode")
        if str(mode).strip() == "quote_snapshot_fallback":
            return "quote_snapshot_fallback_not_pit_safe"
        if len(self.bars) < _MIN_BARS:
            return "kline_bars_lt_260"
        unadjusted = self.facts.get("_unadjusted_ohlcv")
        violations = find_future_dated_paths(
            {
                "ohlcv": self.ohlcv,
                "history": self.history,
                "_unadjusted_ohlcv": unadjusted,
                "query_window": self.facts.get("query_window"),
            },
            day,
        )
        if violations:
            return f"future_dated_field:{violations[0]}"
        for name, rows in (
            ("ohlcv", self.bars),
            ("_unadjusted_ohlcv", list(unadjusted or [])),
        ):
            for row in rows:
                if not isinstance(row, Mapping):
                    return f"invalid_{name}_bar"
                bar_day = parse_recovery_date(row.get("date") or row.get("trade_date"))
                if bar_day is None or bar_day > day:
                    return f"{name}_bar_date_invalid_or_future"
        return None


def _derive_indicators(bars: list[Any]) -> dict[str, object]:
    from research_system.adapters.vendors.uzi_kline_projection import native_kline_data

    return {**calculate_kline_indicators(bars), **native_kline_data(bars)}


def _parse_dual_prices(
    series: _Series,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    facts = series.facts
    adjustment = str(facts.get("ohlcv_adjustment") or "qfq").strip().lower()
    projected: dict[str, object] = {
        "ohlcv": series.bars,
        "kline_daily": deepcopy(series.bars),
        "ohlcv_adjustment": adjustment or "qfq",
    }
    # Both sets of rows have already passed the historical date and shape checks.
    raw = facts.get("_unadjusted_ohlcv")
    unadjusted: list[dict[str, object]] = []
    if isinstance(raw, list) and len(raw) >= _MIN_BARS:
        unadjusted = [dict(row) for row in raw]
    elif adjustment in {"none", "unadjusted", "raw_unadjusted", ""}:
        unadjusted = [dict(row) for row in series.bars]

    envelope = facts.get("_uzi_raw_result")
    indicators = dict(envelope.get("data") or {}) if isinstance(envelope, dict) else {}
    for field in _INDICATORS:
        value = facts.get(field)
        if value is None:
            value = indicators.get(field)
        if not missing_dimension_value(value):
            projected[field] = value
    for key, value in _derive_indicators(series.bars).items():
        if missing_dimension_value(projected.get(key)) and not missing_dimension_value(
            value
        ):
            projected[key] = value
    return projected, unadjusted


def _parse_historical_prices(
    series: _Series, day: date
) -> tuple[dict[str, object], list[dict[str, object]]]:
    if series.uses_ohlcv:
        projected, unadjusted = _parse_dual_prices(series)
    else:
        adjustment = declared_ohlcv_adjustment(series.history) or "none"
        projected = {
            **_derive_indicators(series.bars),
            "ohlcv": series.bars,
            "kline_daily": deepcopy(series.bars),
            "history": series.history,
            "ohlcv_adjustment": adjustment,
        }
        unadjusted = [dict(row) for row in series.bars] if adjustment == "none" else []
    window = series.facts.get("query_window")
    if isinstance(window, dict) and parse_recovery_date(window.get("end")) == day:
        projected["query_window"] = dict(window)
    return projected, unadjusted


def _record_historical_kline(
    snapshot: Mapping[str, object],
    recovery: Mapping[str, object],
    series: _Series,
    source: RecoverySource,
    symbol: str,
    day: date,
) -> dict[str, object]:
    projected, unadjusted = _parse_historical_prices(series, day)
    merged: Mapping[str, Any] = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_kline_historical_pit_recovery_applied",
        force_fields={"ohlcv", "kline_daily", "ohlcv_adjustment"},
    )
    facts = merged["facts"]
    accepted = list(projected)
    if unadjusted:
        facts["_unadjusted_ohlcv"] = unadjusted
        accepted.append("_unadjusted_ohlcv")
    swapped = replace_failed_result(
        merged,
        symbol=symbol,
        recovered_data={
            key: facts[key]
            for key in projected
            if key not in {"history", "query_window"} and key in facts
        },
        recovery_source=source.metadata,
        recovery_provider_id=source.provider_id,
        extra_envelope={"_unadjusted_ohlcv": unadjusted} if unadjusted else None,
        always_update_source=True,
    )
    receipt = build_recovery_receipt(
        status="passed",
        dimension="2_kline",
        as_of_date=day,
        accepted_fields=accepted,
        provider_id=source.provider_id,
    )
    return attach_recovery_receipt(swapped, receipt)


def _parse_live_prices(series: _Series) -> dict[str, object]:
    if series.uses_ohlcv:
        return {
            "ohlcv": series.bars,
            "ohlcv_adjustment": str(series.facts.get("ohlcv_adjustment") or "qfq"),
        }
    return {
        "ohlcv": series.bars,
        "history": series.history,
        "ohlcv_adjustment": declared_ohlcv_adjustment(series.history),
    }


def _parse_native_timeout(snapshot: Mapping[str, Any]) -> bool:
    return bool(
        (snapshot.get("facts") or {}).get("_uzi_raw_result", {}).get("_timeout")
    )


def recover_kline_snapshot(
    *,
    snapshot: Mapping[str, object],
    symbol: str,
    recovery: Mapping[str, object],
    as_of_date: date | None,
) -> dict[str, object]:
    series = _Series.from_provider(recovery)
    source = RecoverySource.from_provider(recovery, "kline_history_fallback")
    if as_of_date is not None:
        reason = series.parse_historical_rejection(as_of_date)
        if reason is not None:
            return reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason=reason,
                recovery=recovery,
                provider_id=source.provider_id,
            )
        return _record_historical_kline(
            snapshot, recovery, series, source, symbol, as_of_date
        )

    if len(series.bars) < _MIN_BARS:
        return append_recovery_trace(snapshot, recovery)
    projected = _parse_live_prices(series)
    merged = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_kline_display_window_recovered_as_full_unadjusted_history",
        force_fields={"ohlcv", "history", "ohlcv_adjustment"},
    )
    if _parse_native_timeout(snapshot):
        return replace_failed_result(
            merged,
            symbol=symbol,
            recovered_data=projected,
            recovery_source=source.metadata,
            recovery_provider_id=source.provider_id,
        )
    return merged
