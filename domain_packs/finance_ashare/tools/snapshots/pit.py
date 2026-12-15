"""Source-bounded projection of historical provider facts into the native dimension schema."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from research_system.common.numbers import parse_finite_float_with_flags

from . import UZI_FETCHER_BY_SNAPSHOT_TYPE
from .quality import (
    UNAVAILABLE_QUALITY_STATUSES,
    apply_dimension_quality_contract,
    missing_dimension_value,
    parse_raw_result,
)

if TYPE_CHECKING:
    from research_system.market_data.historical import HistoricalCapability


def declared_ohlcv_adjustment(history: Mapping[str, object]) -> str | None:
    """Only an explicit raw request proves raw prices; absence proves nothing."""
    adjustment = history.get("adjust")
    if adjustment is None:
        return None
    return "none" if adjustment == "" else str(adjustment)


def project_native_aliases(
    snapshot_type: str, data: Mapping[str, object]
) -> dict[str, object]:
    """Expose native names for observations already present, without refetching."""
    projected = dict(data)
    if snapshot_type == "market" and missing_dimension_value(
        projected.get("market_cap")
    ):
        market_cap = parse_finite_float_with_flags(projected.get("market_cap_raw"))
        if market_cap is not None:
            # Native basic uses 亿 for display and retains full CNY precision
            # separately in market_cap_raw. Never alias raw yuan as plain 亿.
            projected["market_cap"] = f"{market_cap / 1e8:.2f}亿"
    if snapshot_type == "kline" and missing_dimension_value(
        projected.get("kline_daily")
    ):
        bars = projected.get("ohlcv")
        if isinstance(bars, list) and bars:
            projected["kline_daily"] = deepcopy(bars)
    return projected


def parse_historical_facts(
    snapshot_type: str, facts: Mapping[str, Any]
) -> dict[str, object]:
    """Project provider facts into UZI's public per-dimension data shape."""

    preferred = facts.get("_uzi_raw_result")
    if (
        isinstance(preferred, dict)
        and isinstance(preferred.get("_source"), dict)
        and (
            preferred["_source"].get("source_id") in {"tushare", "tushare_proxy"}
            or (
                snapshot_type == "valuation"
                and preferred.get("_valuation_source_policy")
            )
        )
    ):
        return project_native_aliases(snapshot_type, dict(preferred.get("data") or {}))

    if snapshot_type == "market":
        return parse_market_facts(facts)
    if snapshot_type == "fundamental":
        return parse_financial_facts(facts)
    if snapshot_type == "kline":
        return parse_kline_facts(facts)
    if snapshot_type == "valuation":
        return parse_valuation_facts(facts)
    return {
        key: value
        for key, value in facts.items()
        if not str(key).startswith("_") and key != "availability"
    }


def parse_market_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    overview = dict(facts.get("market_overview") or {})
    history = dict(facts.get("market_hist") or {})
    latest = dict(history.get("latest_bar") or {})
    return project_native_aliases(
        "market",
        {
            **{
                key: overview[key]
                for key in (
                    "full_name",
                    "actual_controller",
                    "chairman",
                    "legal_rep",
                    "reg_asset",
                    "office",
                    "website",
                    "province",
                    "city",
                    "employees",
                    "main_business",
                    "business_scope",
                    "turnover_rate",
                    "amplitude",
                    "volume",
                    "turnover",
                    "free_shares",
                    "dividend_yield_ttm",
                    "name_en",
                    "staff_num",
                    "intro",
                    "office_address",
                    "float_shares",
                    "bps",
                    "high_52w",
                    "low_52w",
                    "ytd_return_pct",
                    "volume_unit",
                    "legal_rep",
                    "registered_capital_cny",
                )
                if overview.get(key) is not None
            },
            "code": facts.get("symbol") or overview.get("symbol"),
            "name": overview.get("security_name") or latest.get("name"),
            "price": overview.get("latest_price") or latest.get("close"),
            "change_pct": overview.get("pct_change") or latest.get("pct_change"),
            "industry": overview.get("industry"),
            "market_cap_raw": overview.get("market_cap"),
            "circulating_cap_raw": overview.get("float_market_cap"),
            "pe_ttm": overview.get("pe_ttm"),
            "pe_dynamic": overview.get("pe_dynamic"),
            "pb": overview.get("pb"),
            "total_shares": overview.get("total_shares"),
            "eps": overview.get("eps"),
            "listed_date": overview.get("listed_date"),
            "open": latest.get("open"),
            "high": latest.get("high"),
            "low": latest.get("low"),
            "prev_close": latest.get("pre_close"),
        },
    )


def parse_kline_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    from research_system.adapters.vendors.uzi_kline_projection import native_kline_data

    history = dict(facts.get("history") or facts.get("market_hist") or {})
    bars = [
        dict(row) for row in list(history.get("bars") or []) if isinstance(row, dict)
    ]
    return project_native_aliases(
        "kline",
        {
            **calculate_kline_indicators(bars),
            **native_kline_data(bars),
            "ohlcv": bars,
            "ohlcv_adjustment": declared_ohlcv_adjustment(history),
        },
    )


def parse_valuation_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    valuation = dict(facts.get("valuation") or {})
    history = list(
        valuation.get("history")
        or valuation.get("valuation_history")
        or facts.get("valuation_history")
        or []
    )
    pe = valuation.get("pe") or valuation.get("pe_ttm") or valuation.get("PE(TTM)")
    pb = valuation.get("pb") or valuation.get("市净率")
    return {
        **valuation,
        "pe": pe,
        "pb": pb,
        "pe_history": history,
        "history": history,
        "pe_quantile": _historical_percentile(history, pe, "pe_ttm"),
        "pb_quantile": _historical_percentile(history, pb, "pb"),
    }


def parse_financial_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    history = [
        dict(row)
        for row in list(facts.get("financial_abstract_history") or [])
        if isinstance(row, dict)
    ]
    years: list[str] = []
    revenue: list[float] = []
    profit: list[float] = []
    roe: list[float] = []
    aliases = {
        "year": ("报告期", "报告日期", "report_date", "period", "年份"),
        "revenue": ("营业总收入", "营业收入", "revenue"),
        "profit": ("归母净利润", "净利润", "net_profit"),
        "roe": ("净资产收益率", "加权净资产收益率", "roe"),
    }

    def first(row: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
        return next(
            (row.get(key) for key in keys if row.get(key) not in (None, "")), None
        )

    for row in history:
        period = first(row, aliases["year"])
        if period is None:
            continue
        years.append(str(period)[:10])
        # The historical THS endpoint returns display strings such as
        # ``123.85亿``/``2991.87万``/``9.97%``.  UZI's fetch_financials contract,
        # however, exposes the two monetary histories in 亿 and ROE as plain
        # floats; its score_dimensions implementation performs arithmetic on
        # those lists without coercion.  Normalize at the PIT projection
        # boundary while retaining the untouched provider rows in ``facts``.
        revenue.append(
            _parse_financial_number(
                first(row, aliases["revenue"]),
                monetary_yi=True,
            )
        )
        profit.append(
            _parse_financial_number(
                first(row, aliases["profit"]),
                monetary_yi=True,
            )
        )
        roe.append(_parse_financial_number(first(row, aliases["roe"])))
    return {
        "financial_years": years,
        "revenue_history": revenue,
        "net_profit_history": profit,
        "roe_history": roe,
        "financial_health": facts.get("financial_health") or {},
        "raw": facts.get("financial_abstract") or {},
        **dict(facts.get("financial_data") or {}),
    }


def _parse_financial_number(
    value: Any,
    *,
    monetary_yi: bool = False,
) -> float:
    """Project a provider display value into UZI's numeric history contract."""

    if value in (None, "", "--", "—", "-") or isinstance(value, bool):
        return 0.0
    text = str(value).strip().replace(",", "").replace("%", "")
    multiplier = 1.0
    if monetary_yi:
        if "万亿" in text or "兆" in text:
            multiplier = 10_000.0
            text = text.replace("万亿", "").replace("兆", "")
        elif "亿" in text:
            text = text.replace("亿", "")
        elif "万" in text:
            multiplier = 0.0001
            text = text.replace("万", "")
        elif "元" in text:
            multiplier = 1e-8
            text = text.replace("元", "")
    # The pinned financial score requires numeric slots even for missing display values.
    number = parse_finite_float_with_flags(text)
    if number is None:
        return 0.0
    parsed = number * multiplier
    return parsed if math.isfinite(parsed) else 0.0


def calculate_kline_indicators(bars: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    closes = [
        value
        for row in bars
        if (value := parse_finite_float_with_flags(row.get("close") or row.get("收盘")))
        is not None
    ]
    if not closes:
        return {"stage": None, "ma_align": None, "macd": None}

    def average(size: int, *, offset: int = 0) -> float | None:
        end = len(closes) - offset
        start = end - size
        if start < 0 or end <= 0:
            return None
        return sum(closes[start:end]) / size

    ma20, ma60, ma200 = average(20), average(60), average(200)
    ma200_previous = average(200, offset=60)
    latest = closes[-1]
    stage = _market_stage(latest, ma200, ma200_previous)
    alignment = _moving_average_alignment(ma20, ma60, ma200)

    def ema(values: list[float], period: int) -> list[float]:
        multiplier = 2 / (period + 1)
        output = [values[0]]
        for value in values[1:]:
            output.append(value * multiplier + output[-1] * (1 - multiplier))
        return output

    ema12, ema26 = ema(closes, 12), ema(closes, 26)
    dif = [left - right for left, right in zip(ema12, ema26, strict=True)]
    signal = ema(dif, 9)
    return {
        "stage": stage,
        "ma_align": alignment,
        "ma20": ma20,
        "ma60": ma60,
        "ma200": ma200,
        "macd": {
            "dif": dif[-1],
            "dea": signal[-1],
            "histogram": (dif[-1] - signal[-1]) * 2,
        },
    }


def _market_stage(latest: float, ma200: float | None, previous: float | None) -> str:
    if ma200 is None or previous is None:
        return "insufficient_history"
    if latest > ma200 > previous:
        return "Stage 2"
    if latest < ma200 < previous:
        return "Stage 4"
    return "Stage 1" if ma200 >= previous else "Stage 3"


def _moving_average_alignment(
    ma20: float | None, ma60: float | None, ma200: float | None
) -> str:
    if ma20 is None or ma60 is None or ma200 is None:
        return "insufficient_history"
    if ma20 > ma60 > ma200:
        return "bullish"
    return "bearish" if ma20 < ma60 < ma200 else "mixed"


def _historical_percentile(
    rows: Sequence[object], current: Any, field: str
) -> float | None:
    current_value = parse_finite_float_with_flags(current)
    if current_value is None:
        return None
    values = [
        parsed
        for row in rows
        if isinstance(row, dict)
        and (parsed := parse_finite_float_with_flags(row.get(field))) is not None
        and parsed > 0
    ]
    if not values:
        return None
    return round(100 * sum(value <= current_value for value in values) / len(values), 2)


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
            snapshot_type, dict(existing_envelope.get("data") or {})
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
    for row in list(prepared.get("source_trace") or []):
        if not isinstance(row, dict):
            continue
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
    facts = dict(prepared.get("facts") or {})
    projected = parse_historical_facts(snapshot_type, facts)
    source = dict(prepared.get("source") or {})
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
    field_sources = dict(prepared.get("field_sources") or {})
    native_sources = dict(envelope.get("field_sources") or {})
    _inherit_sources(snapshot_type, projected, provider_id, field_sources, native_sources)
    prepared["field_sources"] = field_sources
    facts["_uzi_raw_result"] = {**envelope, "field_sources": native_sources}
    facts["availability"] = availability
    trace = _parse_source_trace(prepared, start, as_of_date, cutoff_at)
    missing_fields = list(prepared.get("missing_fields") or [])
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
