"""Source-bounded projection of historical provider facts into the native dimension schema."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from domain_packs.finance_ashare import snapshot_facts
from research_system.common.records import iter_records, parse_record, parse_values

from . import UZI_FETCHER_BY_SNAPSHOT_TYPE
from .quality import (
    UNAVAILABLE_QUALITY_STATUSES,
    apply_dimension_quality_contract,
    missing_dimension_value,
    parse_raw_result,
)

if TYPE_CHECKING:
    from research_system.market_data.historical import HistoricalCapability


declared_ohlcv_adjustment = snapshot_facts.declared_ohlcv_adjustment
project_native_aliases = snapshot_facts.project_native_aliases
parse_historical_facts = snapshot_facts.parse_historical_facts
parse_market_facts = snapshot_facts.parse_market_facts
parse_kline_facts = snapshot_facts.parse_kline_facts
parse_valuation_facts = snapshot_facts.parse_valuation_facts
parse_financial_facts = snapshot_facts.parse_financial_facts
calculate_kline_indicators = snapshot_facts.calculate_kline_indicators


def bind_historical_failure(
    snapshot: dict[str, Any], *, as_of_date: date | None, cutoff_at: datetime | None
) -> dict[str, object]:
    if as_of_date is None:
        return snapshot
    from research_system.market_data.historical import historical_failure_snapshot
    kind: Any = snapshot.get("snapshot_type")
    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(kind, kind)
    return historical_failure_snapshot(
        snapshot, dimension=dimension, as_of_date=as_of_date, cutoff_at=cutoff_at,
    ) or snapshot


def historical_capability_gap_snapshot(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    as_of_date: date,
    cutoff_at: datetime | None,
) -> dict[str, object]:
    """Return an explicit non-fabricated result for a live-only skill.

    A historical request must never run a live-only provider and then stamp
    its response with the requested date.  Keeping this as a normal snapshot
    lets collection diagnostics explain the capability gap without losing the
    attempted slot.
    """

    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type, snapshot_type)
    retrieved_at = datetime.now(UTC).isoformat()
    return {
        "snapshot_type": snapshot_type,
        "symbol": symbol,
        "query": query,
        "snapshot_date": as_of_date.isoformat(),
        "retrieved_at": retrieved_at,
        "facts": {
            "availability": "data_gap",
            "data_gap": ["historical_provider_contract_missing"],
            "_uzi_raw_result": {
                "ticker": symbol,
                "data": {},
                "source": dimension,
                "fallback": True,
                "error": "historical_provider_contract_missing",
            },
        },
        "quality_status": "data_gap",
        "degraded": True,
        "degrade_reason": "historical_provider_contract_missing",
        "missing_fields": [f"{snapshot_type}.historical_provider_contract"],
        "source_trace": [
            {
                "source_id": dimension,
                "status": "not_supported",
                "reason_code": "historical_provider_contract_missing",
                "query_window": {
                    "start": as_of_date.isoformat(),
                    "end": as_of_date.isoformat(),
                },
                "cutoff_at": cutoff_at.isoformat() if cutoff_at else None,
            }
        ],
        "historical_reconstruction": {
            "safe": True,
            "strategy": "current_only",
            "requested_as_of_date": as_of_date.isoformat(),
            "cutoff_at": cutoff_at.isoformat() if cutoff_at else None,
            "window_start": as_of_date.isoformat(),
            "window_end": as_of_date.isoformat(),
            "proof_basis": "provider_did_not_run_live_only_contract",
        },
    }


def _query_start(
    facts: Mapping[str, Any], snapshot_type: str, as_of_date: date, capability: HistoricalCapability,
) -> date:
    start = as_of_date - timedelta(days=max(0, capability.window_days))
    # These adapters declare the actual request/filter window. A capability's
    # maximum lookback must not be presented as a successfully queried range.
    window = facts.get("query_window")
    if isinstance(window, dict):
        actual_start = date.fromisoformat(window["start"])
        actual_end = date.fromisoformat(window["end"])
        if not start <= actual_start <= actual_end == as_of_date:
            raise ValueError(
                f"{snapshot_type} query window does not match requested PIT range"
            )
        start = actual_start
    return start


def _parse_envelope(
    prepared: Mapping[str, Any], facts: Mapping[str, Any], projected: Mapping[str, object],
    snapshot_type: str, provider_id: str, availability: str,
) -> Mapping[str, Any]:
    existing_envelope = facts.get("_uzi_raw_result")
    if not isinstance(existing_envelope, dict):
        provenance = {"error": prepared.get("degrade_reason") or availability} if availability != "available" else {}
        return {
            "ticker": prepared.get("symbol"),
            "data": projected,
            "source": provider_id,
            "fallback": bool(prepared.get("fallback_applied")),
            **provenance,
        }
    if snapshot_type in {"market", "kline"}:
        # Keep the public native envelope in step with compatibility aliases;
        # the original provider facts remain available beside this projection.
        native_data = project_native_aliases(
            snapshot_type, parse_record(existing_envelope.get("data"))
        )
        if snapshot_type == "market":
            for field in projected:
                if missing_dimension_value(native_data.get(field)) and not missing_dimension_value(projected.get(field)):
                    native_data[field] = projected[field]
        return {**existing_envelope, "data": native_data}
    return existing_envelope


def _projection_aliases(snapshot_type: str, projected: Mapping[str, object]) -> dict[str, str]:
    projection_aliases: dict[str, str] = {
        "market": {
            "eps": "market_overview.eps",
            "listed_date": "market_overview.listed_date",
            "market_cap": "market_overview.market_cap",
        },
        "kline": {"kline_daily": "history.bars"},
    }.get(snapshot_type, {})
    if snapshot_type == "market":
        names = {"name": "security_name", "price": "latest_price", "change_pct": "pct_change",
                 "market_cap_raw": "market_cap", "circulating_cap_raw": "float_market_cap"}
        projection_aliases.update({key: "market_overview." + names.get(key, key) for key in projected
                                   if key not in projection_aliases and key not in {"open", "high", "low", "prev_close"}})
    return projection_aliases


def _inherit_sources(
    snapshot_type: str, projected: Mapping[str, object], provider_id: str,
    field_sources: dict[str, object], native_sources: dict[str, object],
) -> None:
    for field, original_path in _projection_aliases(snapshot_type, projected).items():
        if missing_dimension_value(projected.get(field)):
            continue
        source_path = original_path
        inherited = native_sources.get(field) or field_sources.get(field)
        if field == "market_cap":
            inherited = inherited or native_sources.get("market_cap_raw")
        elif field == "kline_daily":
            inherited = inherited or native_sources.get("ohlcv")
        while not inherited and source_path:
            inherited = field_sources.get(source_path)
            source_path = source_path.rpartition(".")[0]
        inherited = inherited or field_sources.get(field) or provider_id
        field_sources[field] = inherited
        native_sources[field] = inherited
    if snapshot_type == "kline":
        inherited = field_sources.get("history.bars") or field_sources.get("history") or provider_id
        provider = inherited.get("provider", provider_id) if isinstance(inherited, dict) else inherited
        for field in ("indicators", "stage", "ma_align", "macd", "rsi", "ma5", "ma20", "ma60", "ma200",
                      "candles_60d", "ma20_60d", "ma60_60d", "close_60d", "kline_stats"):
            if not missing_dimension_value(projected.get(field)):
                native_sources.setdefault(field, {"provider": provider, "origin": "derived",
                    "method": "pinned_uzi_kline_calculation", "source_fields": ["history.bars"]})
                field_sources.setdefault(field, native_sources[field])


def _parse_source_trace(
    prepared: Mapping[str, Any], start: date, as_of_date: date, cutoff_at: datetime | None,
) -> list[dict[str, object]]:
    trace = []
    for row in iter_records(parse_values(prepared.get("source_trace"))):
        trace.append(
            {
                **row,
                "query_window": row.get("query_window")
                or {
                    "start": start.isoformat(),
                    "end": as_of_date.isoformat(),
                },
                "cutoff_at": cutoff_at.isoformat() if cutoff_at else None,
            }
        )
    return trace


def _proof_basis(snapshot_type: str, trace: Sequence[Mapping[str, object]]) -> str:
    proof_basis = "source_bounded_point_in_time_query"
    if snapshot_type in {"materials", "futures"}:
        price_queries = [
            row for row in trace if row.get("query_scope") == "futures_prices"
        ]
        if not any(row.get("request_executed") is True for row in price_queries):
            proof_basis = "no_market_observations_without_query"
        elif any(
            row.get("retained_count") or row.get("bounded_query_completed")
            for row in price_queries
        ):
            proof_basis = "date_filtered_provider_series"
        else:
            proof_basis = "failed_request_without_market_observations"
    return proof_basis


def parse_point_in_time_snapshot(
    snapshot: Mapping[str, Any], *, snapshot_type: str, as_of_date: date, cutoff_at: datetime | None,
) -> dict[str, object]:
    """Keep the historical query evidence alongside the provider facts and native projection."""
    from research_system.market_data.historical import capability_for_dimension

    prepared = dict(snapshot)
    facts = parse_record(prepared.get("facts"))
    projected = parse_historical_facts(snapshot_type, facts)
    source = parse_record(prepared.get("source"))
    provider_id = str(source.get("provider_id") or source.get("source_id") or snapshot_type)
    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type, snapshot_type)
    capability = capability_for_dimension(dimension)
    start = _query_start(facts, snapshot_type, as_of_date, capability)
    retrieved_at = datetime.now(UTC).isoformat()
    availability = str(facts.get("availability") or "").strip().lower()
    if availability not in UNAVAILABLE_QUALITY_STATUSES and projected:
        availability = "available"
    elif not availability:
        availability = "data_gap"
    envelope = _parse_envelope(prepared, facts, projected, snapshot_type, provider_id, availability)
    field_sources = parse_record(prepared.get("field_sources"))
    native_sources = parse_record(envelope.get("field_sources"))
    _inherit_sources(snapshot_type, projected, provider_id, field_sources, native_sources)
    prepared["field_sources"] = field_sources
    facts["_uzi_raw_result"] = {**envelope, "field_sources": native_sources}
    facts["availability"] = availability
    trace = _parse_source_trace(prepared, start, as_of_date, cutoff_at)
    missing_fields = parse_values(prepared.get("missing_fields"))
    partial = availability == "available" and bool(capability.current_only_fields)
    prepared.update(
        {
            "snapshot_date": as_of_date.isoformat(),
            "retrieved_at": retrieved_at,
            "facts": facts,
            "source_trace": trace,
            "quality_status": (
                "partial"
                if partial
                else availability
            ),
            "degraded": availability != "available"
            or bool(capability.current_only_fields),
            "degrade_reason": (
                "historical_optional_fields_unavailable"
                if partial
                else prepared.get("degrade_reason")
            ),
            "missing_fields": missing_fields
            + [f"{snapshot_type}.{field}" for field in capability.current_only_fields],
            "historical_reconstruction": {
                "safe": True,
                "strategy": capability.strategy,
                "requested_as_of_date": as_of_date.isoformat(),
                "cutoff_at": cutoff_at.isoformat() if cutoff_at else None,
                "window_start": start.isoformat(),
                "window_end": as_of_date.isoformat(),
                "recoverable_fields": list(capability.recoverable_fields),
                "current_only_fields": list(capability.current_only_fields),
                "proof_basis": _proof_basis(snapshot_type, trace),
            },
            "field_coverage": {
                "recoverable_fields": list(capability.recoverable_fields),
                "current_only_fields": list(capability.current_only_fields),
                "present_fields": sorted(
                    field
                    for field in capability.recoverable_fields
                    if not missing_dimension_value(projected.get(field))
                ),
            },
        }
    )
    return apply_dimension_quality_contract(prepared)


def _parse_dependency(
    snapshot: Mapping[str, Any],
    as_of_date: date | None,
    dimension: Literal["0_basic", "8_materials"],
) -> dict[str, object] | None:
    raw = parse_raw_result(snapshot)
    if raw is None or as_of_date is None:
        return raw
    context = snapshot.get("historical_reconstruction")
    if (
        context
        and context.get("safe") is True
        and context.get("requested_as_of_date") == as_of_date.isoformat()
    ):
        raw["_pit_context"] = (
            dict(context) if dimension == "0_basic" else deepcopy(context)
        )
    return raw


@dataclass(frozen=True)
class SnapshotDependencies:
    """Resolve provider tickers once, before any downstream skill uses the basic data."""

    basic: Mapping[str, dict[str, object]]
    tickers: Mapping[str, str]
    fixed: bool
    materials: Mapping[str, dict[str, object]] | None
    as_of_date: date | None

    @classmethod
    def from_snapshots(
        cls,
        market: Mapping[str, dict[str, object]],
        fixed_basic: Mapping[str, dict[str, object]] | None,
        fixed_materials: Mapping[str, dict[str, object]] | None,
        as_of_date: date | None,
    ) -> SnapshotDependencies:
        basic = {
            symbol: raw
            for symbol, row in market.items()
            if (raw := _parse_dependency(row, as_of_date, "0_basic")) is not None
        }
        if fixed_basic is not None:
            basic.update(deepcopy(dict(fixed_basic)))
        tickers = {
            symbol: str(raw.get("ticker") or symbol).strip() or symbol
            for symbol, raw in basic.items()
        }
        return cls(basic, tickers, fixed_basic is not None, fixed_materials, as_of_date)

    def invocation_symbol(self, symbol: str) -> str:
        return self.tickers.get(symbol, symbol)

    def for_symbol(self, symbol: str) -> dict[str, dict[str, object]] | None:
        raw = self.basic.get(symbol)
        if raw is None:
            return None
        # Concurrent dimensions must not mutate the same caller-bound revision.
        return {"0_basic": deepcopy(raw) if self.fixed else raw}

    def for_futures(
        self,
        symbol: str,
        snapshot: dict[str, object] | None,
        *,
        native: bool,
    ) -> dict[str, dict[str, object]] | None:
        """None means a required fixed input is missing. A live call may have no dependencies."""
        inputs = self.for_symbol(symbol)
        if inputs is None:
            inputs = {}
        if snapshot is not None:
            if native:
                raw = _parse_dependency(snapshot, self.as_of_date, "8_materials")
                if raw is not None:
                    inputs["8_materials"] = raw
            else:
                inputs["materials"] = snapshot
        elif self.materials is not None and symbol in self.materials:
            inputs["8_materials"] = deepcopy(self.materials[symbol])
            return inputs
        if self.fixed:
            materials = inputs.get("8_materials")
            if materials is None or not isinstance(materials.get("data"), Mapping):
                return None
        return inputs
