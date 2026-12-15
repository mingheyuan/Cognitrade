"""TuShare continuous futures, reported SHFE inventory and input-material prices."""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from datetime import date, timedelta
from functools import partial
from threading import Event, Lock
from time import monotonic
from typing import NamedTuple, NotRequired, Protocol, TypedDict, cast

from research_system.adapters.tushare.client import (
    commodity_cache_source,
    inventory_provider,
)
from research_system.adapters.tushare.queries import Rows, RowSource
from research_system.common.numbers import to_positive_float
from research_system.common.timeutil import parse_date_prefix as compact_date
from research_system.common.timeutil import parse_date_prefix_iso

SnapshotInputs = Mapping[str, dict[str, object]] | None


class CommodityQuery(RowSource, Protocol):
    target: date


class _Candidate(NamedTuple):
    name: str | None
    native_code: str | None
    product: str
    exchange: str
    continuous: str


class _Point(TypedDict):
    date: str
    price: float
    contract: str
    name: str | None
    price_kind: str


class _Observation(TypedDict):
    contract: object
    name: object
    start: str
    end: str
    data_points: int
    trend_pct: float


class _Inventory(TypedDict):
    data: dict[str, object]
    field_sources: NotRequired[dict[str, object]]


class _InventoryCheck(Protocol):
    def __call__(self, result: _Inventory, *, as_of_date: date) -> _Inventory: ...


_EXCHANGE = {
    **dict.fromkeys(("CU", "AU", "AG", "AL", "ZN", "NI", "SN", "PB", "RB", "BU"), "SHF"),
    **dict.fromkeys(("I", "J", "JM", "C", "A", "M", "P", "LH", "PP", "V"), "DCE"),
    **dict.fromkeys(("FG", "MA", "ZC"), "ZCE"),
    "SC": "INE",
    "LC": "GFE",
}


def _parse_dependency(
    dependencies: SnapshotInputs, names: tuple[str, ...], target: date, historical: bool
) -> Mapping[str, object]:
    if dependencies is None:
        return {}
    for name in names:
        value = dependencies.get(name)
        if historical:
            if not value:
                continue
            proof = cast(
                Mapping[str, object] | None,
                value.get("historical_reconstruction") or value.get("_pit_context"),
            )
            if (
                not proof
                or proof.get("safe") is not True
                or proof.get("requested_as_of_date") != target.isoformat()
            ):
                continue
        if isinstance(value, dict):
            return cast(Mapping[str, object], value.get("data") or value.get("facts") or value)
    return {}


def _industry(q: CommodityQuery, code: str, dependencies: SnapshotInputs, historical: bool) -> str:
    basic = _parse_dependency(dependencies, ("0_basic", "basic", "market"), q.target, historical)
    industry = basic.get("industry")
    if not industry:
        overview = cast(Mapping[str, object] | None, basic.get("market_overview"))
        if overview:
            industry = overview.get("industry")
    if industry:
        return str(industry)
    cutoff = q.target.strftime("%Y%m%d")
    visible: list[tuple[str, dict[str, object]]] = []
    rows = [
        row
        for current in ("Y", "N")
        for row in q.rows("index_member_all", ts_code=code, is_new=current, optional=True)
    ]
    for row in rows:
        if row.get("ts_code") != code:
            continue
        start = compact_date(row.get("in_date"))
        end = compact_date(row.get("out_date"))
        if start and start <= cutoff and (not row.get("out_date") or end > cutoff):
            visible.append((start, row))
    if not visible:
        return ""
    row = max(visible, key=lambda item: item[0])[1]
    return cast(str, row.get("l2_name") or row.get("l3_name") or row.get("l1_name") or "")


def _parse_materials(
    industry: str, dependencies: SnapshotInputs, target: date, historical: bool
) -> list[_Candidate]:
    from research_system.adapters.finance import finance

    dimensions = finance.dimensions
    material = _parse_dependency(dependencies, ("8_materials", "materials"), target, historical)
    entries = cast(Iterable[object] | None, material.get("materials_detail"))
    rows = [item for item in entries if isinstance(item, dict)] if entries else []
    if historical:
        allowed = {
            code
            for _, code in dimensions.material_contracts(str(material.get("industry_resolved") or ""))
        }
        rows = [
            r
            for r in rows
            if r.get("code") in allowed
            and dimensions.historical_material_row_safe(r, as_of_date=target)
        ]
    if rows:
        candidates = [(r.get("name"), r.get("code")) for r in rows]
    else:
        mapping = dimensions.industry_materials
        matches = mapping.get(industry)
        if matches is None and industry:
            matches = next(
                (value for key, value in mapping.items() if key in industry or industry in key), ()
            )
        candidates = list(matches) if matches else []
    # The three-candidate limit precedes removal of unknown exchanges.
    result = []
    for name, native in candidates[:3]:
        product = str(native or "").removesuffix("0").upper()
        exchange = _EXCHANGE.get(product)
        if exchange:
            result.append(_Candidate(name, native, product, exchange, f"{product}.{exchange}"))
    return result


def summarize_material_trends(details: Iterable[Mapping[str, object]]) -> dict[str, object]:
    """Match native equal-weight averaging using only observed input trends."""
    observations: list[_Observation] = []
    for row in details:
        value = row.get("trend_pct_12m")
        dates = cast(Sequence[str] | None, row.get("price_history_dates_12m"))
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not dates
            or len(set(dates)) < 2
        ):
            continue
        observations.append(
            {
                "contract": row["ts_code"],
                "name": row["name"],
                "start": min(dates),
                "end": max(dates),
                "data_points": len(dates),
                "trend_pct": value,
            }
        )
    if not observations:
        return {}
    average = sum(row["trend_pct"] for row in observations) / len(observations)
    start = min(row["start"] for row in observations)
    end = max(row["end"] for row in observations)
    # Native takes each material's latest up-to-250 prices and averages the
    # changes. Keep that formula without claiming every series spans 12 months.
    return {
        "price_trend": f"区间均 {average:+.1f}%（{start}至{end}）",
        "price_trend_details": {
            "method": "arithmetic_mean",
            "value_pct": average,
            "basis": "each_material_observed_window",
            "observations": observations,
        },
    }


_CacheKey = tuple[str, str, str, str, str]


class _CachedTable(NamedTuple):
    created_at: float
    rows: Rows
    queries: Rows
    interfaces: list[str]


class _Trace(NamedTuple):
    interfaces: Sequence[str]
    queries: Sequence[dict[str, object]]
    errors: Sequence[dict[str, str]]


_COMMODITY_CACHE_MAXSIZE = 512
_COMMODITY_CACHE_TTL_SECONDS = 3600.0
_COMMODITY_CACHE_LOCK = Lock()
_COMMODITY_CACHE: OrderedDict[_CacheKey, _CachedTable] = OrderedDict()
_COMMODITY_INFLIGHT: dict[_CacheKey, Event] = {}


def clear_commodity_price_cache() -> None:
    """Clear the bounded commodity/futures price cache (used between tests/runs)."""
    with _COMMODITY_CACHE_LOCK:
        _COMMODITY_CACHE.clear()
        _COMMODITY_INFLIGHT.clear()


def _query_client(q: CommodityQuery) -> object:
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )

    # Public row-only providers need not expose a client.
    return q.client if isinstance(q, DimensionQueries) else getattr(q, "client", None)


def _query_trace(q: CommodityQuery) -> _Trace:
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )

    if isinstance(q, DimensionQueries):
        trace = _Trace(q.interfaces, q.queries, q.errors)
    else:
        # External cache participants may supply only some diagnostic sequences.
        trace = _Trace(
            getattr(q, "interfaces", ()), getattr(q, "queries", ()), getattr(q, "errors", ())
        )
    return trace


def _replay_table(q: CommodityQuery, cached: _CachedTable) -> Rows:
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )

    if isinstance(q, DimensionQueries):
        q.interfaces.extend(cached.interfaces)
        q.queries.extend(deepcopy(cached.queries))
    else:
        # Only mutable logs on external row providers accept the cached trace.
        interfaces = getattr(q, "interfaces", None)
        queries = getattr(q, "queries", None)
        if isinstance(interfaces, list):
            interfaces.extend(cached.interfaces)
        if isinstance(queries, list):
            queries.extend(deepcopy(cached.queries))
    return deepcopy(cached.rows)


def _claim_table(q: CommodityQuery, key: _CacheKey) -> Rows | Event | None:
    while True:
        with _COMMODITY_CACHE_LOCK:
            cached = _COMMODITY_CACHE.get(key)
            if cached is not None:
                if monotonic() - cached.created_at <= _COMMODITY_CACHE_TTL_SECONDS:
                    _COMMODITY_CACHE.move_to_end(key)
                    return _replay_table(q, cached)
                del _COMMODITY_CACHE[key]
            inflight = _COMMODITY_INFLIGHT.get(key)
            if inflight is None:
                inflight = Event()
                _COMMODITY_INFLIGHT[key] = inflight
                return inflight
        inflight.wait(timeout=30.0)
        with _COMMODITY_CACHE_LOCK:
            if key not in _COMMODITY_CACHE and (key not in _COMMODITY_INFLIGHT or inflight.is_set()):
                # The original owner failed or was cleared. Waiters query independently.
                return None


def _cached_commodity_rows(
    q: CommodityQuery,
    api: str,
    *,
    ts_code: str,
    start_date: str,
    end_date: str,
    optional: bool = True,
    paginate: bool = False,
) -> Rows:
    fetch = partial(
        q.rows,
        api,
        ts_code=ts_code,
        start_date=start_date,
        end_date=end_date,
        optional=optional,
        paginate=paginate,
    )
    source_id = commodity_cache_source(_query_client(q))
    if source_id is None:
        return fetch()
    key = (source_id, str(ts_code), str(start_date), str(end_date), str(api))
    claim = _claim_table(q, key)
    if claim is None:
        return fetch()
    return claim if isinstance(claim, list) else _publish_table(q, key, fetch)


def _publish_table(q: CommodityQuery, key: _CacheKey, fetch: Callable[[], Rows]) -> Rows:
    try:
        before = _query_trace(q)
        query_count, error_count, interface_count = (
            len(before.queries),
            len(before.errors),
            len(before.interfaces),
        )
        rows = fetch()
        after = _query_trace(q)
        if not after.errors[error_count:]:
            entry = _CachedTable(
                monotonic(),
                deepcopy(rows),
                deepcopy(list(after.queries[query_count:])),
                list(after.interfaces[interface_count:]),
            )
            with _COMMODITY_CACHE_LOCK:
                _COMMODITY_CACHE[key] = entry
                _COMMODITY_CACHE.move_to_end(key)
                while len(_COMMODITY_CACHE) > _COMMODITY_CACHE_MAXSIZE:
                    _COMMODITY_CACHE.popitem(last=False)
        return rows
    finally:
        with _COMMODITY_CACHE_LOCK:
            owner_event = _COMMODITY_INFLIGHT.pop(key, None)
            if owner_event is not None:
                owner_event.set()


def fetch_weekly_inventory(q: CommodityQuery, product: str, exchange: str) -> dict[str, object]:
    """SHFE's reported inventory is not the separate warehouse-receipt API."""

    # Official fut_inv_weekly documentation only covers SHFE disclosures.
    if exchange != "SHF":
        return {}
    start = (q.target - timedelta(days=45)).strftime("%Y%m%d")
    end = q.target.strftime("%Y%m%d")
    rows = _cached_commodity_rows(
        q, "fut_inv_weekly", ts_code=product, start_date=start, end_date=end, optional=True
    )
    if len(rows) >= 3000:
        return {}
    rows = [
        r
        for r in rows
        if str(r.get("ts_code", "")).upper() == product
        and str(r.get("exchange", "")).upper() in ("SHFE", "SHF")
        and start <= compact_date(r.get("trade_date")) <= end
    ]
    if not rows:
        return {}
    latest = max(compact_date(r["trade_date"]) for r in rows)
    rows = [r for r in rows if compact_date(r["trade_date"]) == latest]
    # Preserve the original table for the shared subtotal validator. It must
    # not sum warehouse rows, regional subtotals and the grand total together.
    result = {
        "inventory_detail": {
            "trade_date": parse_date_prefix_iso(latest),
            "ts_code": product,
            "exchange": "SHFE",
            "records": rows,
            "source_interface": "fut_inv_weekly",
            "provider": inventory_provider(_query_client(q)),
            "coverage_scope": "SHFE_reported_exchange_inventory",
        }
    }
    from research_system.adapters.vendors.uzi_inventory_policy import (
        normalize_futures_inventory_result,
    )

    validate: _InventoryCheck = normalize_futures_inventory_result
    normalized = validate({"data": {"contract_code": product + "0", **result}}, as_of_date=q.target)
    data = normalized["data"]
    data.pop("contract_code")
    data["_field_provenance"] = normalized.get("field_sources", {})
    return data


def _price_series(
    q: CommodityQuery, contract: _Candidate, start: str, end: str, limit: int
) -> list[_Point]:
    from research_system.adapters.vendors.tushare_dimension_router import (
        select_visible_rows,
    )

    rows = _cached_commodity_rows(
        q,
        "fut_daily",
        ts_code=contract.continuous,
        start_date=start,
        end_date=end,
        optional=True,
        paginate=True,
    )
    prices: dict[str, float] = {}
    for row in select_visible_rows(rows, q.target, "trade_date"):
        if row.get("ts_code") == contract.continuous:
            close = to_positive_float(row.get("close"))
            if close is not None:
                prices[row["trade_date"]] = close
    return [
        {
            "date": parse_date_prefix_iso(day),
            "price": prices[day],
            "contract": contract.continuous,
            "name": contract.name,
            "price_kind": "futures_main_continuous",
        }
        for day in sorted(prices)[-limit:]
    ]


def _contract_mapping(
    q: CommodityQuery, contract: _Candidate, start: str, end: str
) -> dict[str, object]:
    from research_system.adapters.vendors.tushare_dimension_router import (
        select_visible_rows,
    )

    rows = _cached_commodity_rows(
        q, "fut_mapping", ts_code=contract.continuous, start_date=start, end_date=end, optional=True
    )
    mapping = [
        r
        for r in select_visible_rows(rows, q.target, "trade_date")
        if r.get("ts_code") == contract.continuous
    ]
    result: dict[str, object] = {
        "continuous_contract": contract.continuous,
        "native_code": contract.native_code,
        "mapping_basis": "uzi_industry_materials",
        "origin_type": "derived",
    }
    if mapping:
        result["daily_mapping"] = sorted(mapping, key=lambda r: r["trade_date"])
    return result


def _futures_snapshot(
    contract: _Candidate,
    inventory: dict[str, object],
    series: list[_Point],
    closes: list[float],
    label: str | None,
    mapping: dict[str, object],
    start: str,
    end: str,
) -> dict[str, object]:
    return {
        "linked_contract": contract.name,
        "contract_code": contract.native_code,
        "ts_code": contract.continuous,
        **inventory,
        "latest_price": closes[-1],
        "price_history_60d": closes,
        "prices": series,
        "price_history_dates_60d": [r["date"] for r in series],
        "latest_record_date": series[-1]["date"],
        # The native fetcher and renderer name the same observed trend differently.
        "contract_trend": label,
        "price_trend": label,
        "contract_mapping": mapping,
        "query_window": {"start": parse_date_prefix_iso(start), "end": parse_date_prefix_iso(end)},
        "source_note": "UZI 原料映射；期货主连价格，不代表公司实际采购价",
    }


def collect_commodity_dimension(
    dimension: str,
    q: CommodityQuery,
    code: str,
    dependencies: SnapshotInputs = None,
    historical: bool = False,
    *,
    _coverage_out: dict[str, bool] | None = None,
) -> dict[str, object]:
    industry = _industry(q, code, dependencies, historical)
    candidates = _parse_materials(industry, dependencies, q.target, historical)
    details: Rows = []
    prices: list[_Point] = []
    mappings: dict[str, dict[str, object]] = {}
    start = (q.target - timedelta(days=550 if dimension == "8_materials" else 140)).strftime("%Y%m%d")
    end = q.target.strftime("%Y%m%d")
    limit = 250 if dimension == "8_materials" else 60
    for contract in candidates:
        series = _price_series(q, contract, start, end, limit)
        inventory = (
            fetch_weekly_inventory(q, contract.product, contract.exchange)
            if dimension == "9_futures"
            else {}
        )
        if not series:
            if inventory:
                return {
                    "linked_contract": contract.name,
                    "contract_code": contract.native_code,
                    "ts_code": contract.continuous,
                    **inventory,
                }
            continue
        closes = [r["price"] for r in series]
        # A single observation is insufficient for reporting the futures interval.
        has_interval = dimension != "9_futures" or len({r["date"] for r in series}) >= 2
        trend = (closes[-1] / closes[0] - 1) * 100 if has_interval else None
        label = f"区间 {trend:+.1f}%" if trend is not None else None
        mapping = _contract_mapping(q, contract, start, end)
        if dimension == "9_futures":
            return _futures_snapshot(contract, inventory, series, closes, label, mapping, start, end)
        mappings[contract.continuous] = mapping
        details.append(
            {
                "name": contract.name,
                "code": contract.native_code,
                "ts_code": contract.continuous,
                "latest_price": closes[-1],
                "price_history_12m": closes,
                "price_history_dates_12m": [r["date"] for r in series],
                "latest_record_date": series[-1]["date"],
                "latest_record": series[-1],
                "price_history": series,
                "data_points": len(series),
                "trend_pct_12m": trend,
                "trend_label": label,
                "price_kind": "futures_main_continuous",
            }
        )
        prices.extend(series)
    if not details:
        return {}
    if _coverage_out is not None:
        _coverage_out["all_covered"] = len(details) >= len(candidates)
    return _materials_snapshot(details, prices, mappings, industry, q.target)


def _materials_snapshot(
    details: Rows,
    prices: list[_Point],
    mappings: dict[str, dict[str, object]],
    industry: str,
    target: date,
) -> dict[str, object]:
    return {
        "core_material": " / ".join(cast(str, r["name"]) for r in details),
        "materials_detail": details,
        **summarize_material_trends(details),
        "price_history_12m": details[0]["price_history_12m"],
        "prices": prices,
        "price_history_dates_12m": details[0]["price_history_dates_12m"],
        "latest_record_date": details[0]["latest_record_date"],
        "industry_resolved": industry,
        "exposure": {
            "industry": industry,
            "materials": [cast(str, r["name"]) for r in details],
            "origin_type": "derived",
            "basis": "uzi_industry_materials",
        },
        "contract_mapping": mappings,
        "query_window": {
            "start": (target - timedelta(days=550)).isoformat(),
            "end": target.isoformat(),
        },
    }


def collect_trap_inputs(
    q: CommodityQuery, code: str, dependencies: SnapshotInputs = None, historical: bool = False
) -> dict[str, object]:
    """Supply facts to the original eight-signal scan without inventing verdicts."""
    from research_system.adapters.vendors.tushare_dimension_router import (
        select_visible_rows,
    )

    rows = q.rows(
        "daily",
        ts_code=code,
        start_date=(q.target - timedelta(days=45)).strftime("%Y%m%d"),
        end_date=q.target.strftime("%Y%m%d"),
        optional=True,
    )
    rows = [r for r in select_visible_rows(rows, q.target, "trade_date") if r.get("ts_code") == code]
    financial = q.rows(
        "fina_indicator",
        ts_code=code,
        start_date=f"{q.target.year - 1}0101",
        end_date=q.target.strftime("%Y%m%d"),
        optional=True,
    )
    financial = [
        r
        for r in select_visible_rows(financial, q.target, "end_date", published=True)
        if r.get("ts_code") == code
    ]
    inputs: dict[str, Rows] = {}
    if rows:
        inputs["price_history"] = sorted(rows, key=lambda r: cast(str, r["trade_date"]))
    if financial:
        inputs["financial_indicators"] = sorted(
            financial, key=lambda r: cast(str, r["end_date"]), reverse=True
        )
    return {"supplementary_inputs": inputs} if inputs else {}
