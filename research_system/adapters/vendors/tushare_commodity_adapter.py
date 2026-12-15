"""Commodity inputs for existing UZI material/futures fallbacks."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from datetime import timedelta
import math
from threading import Event, Lock
from time import monotonic
from typing import Any

from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix_iso


_EXCHANGE = {
    **dict.fromkeys(("CU", "AU", "AG", "AL", "ZN", "NI", "SN", "PB", "RB", "BU"), "SHF"),
    **dict.fromkeys(("I", "J", "JM", "C", "A", "M", "P", "LH", "PP", "V"), "DCE"),
    **dict.fromkeys(("FG", "MA", "ZC"), "ZCE"),
    "SC": "INE", "LC": "GFE",
}


def _dependency(dependencies, *names):
    for name in names:
        value = (dependencies or {}).get(name)
        if isinstance(value, dict):
            return value.get("data") or value.get("facts") or value
    return {}


def _safe_dependency(dependencies, names, target, historical):
    if not historical:
        return _dependency(dependencies, *names)
    for name in names:
        value = (dependencies or {}).get(name) or {}
        proof = value.get("historical_reconstruction") or value.get("_pit_context") or {}
        if proof.get("safe") is True and proof.get("requested_as_of_date") == target.isoformat():
            return _dependency(dependencies, name)
    return {}


def _industry(q, code, dependencies, historical):
    from .tushare_dimension_router import compact_date

    basic = _safe_dependency(dependencies, ("0_basic", "basic", "market"), q.target, historical)
    industry = basic.get("industry") or (basic.get("market_overview") or {}).get("industry")
    if industry:
        return str(industry)
    rows = []
    for current in ("Y", "N"):
        rows.extend(q.rows("index_member_all", ts_code=code, is_new=current, optional=True))
    cutoff = q.target.strftime("%Y%m%d")
    visible = [r for r in rows if r.get("ts_code") == code and compact_date(r.get("in_date"))
               and compact_date(r["in_date"]) <= cutoff
               and (not r.get("out_date") or compact_date(r["out_date"]) > cutoff)]
    if not visible:
        return ""
    row = max(visible, key=lambda r: compact_date(r["in_date"]))
    return row.get("l2_name") or row.get("l3_name") or row.get("l1_name") or ""


def _materials(industry, dependencies, target, historical):
    # Reuse the host's existing UZI industry mapping. This is a derived
    # industry exposure, not a claim about a company's disclosed cost share.
    from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import (
        UZI_INDUSTRY_MATERIALS,
        UziSourceSnapshotSkill,
    )
    material = _safe_dependency(dependencies, ("8_materials", "materials"), target, historical)
    rows = material.get("materials_detail") or []
    if historical:
        allowed = {code for _, code in UziSourceSnapshotSkill._material_contracts(str(material.get("industry_resolved") or ""))}
        rows = [r for r in rows if isinstance(r, dict) and r.get("code") in allowed
                and UziSourceSnapshotSkill._historical_material_row_safe(r, as_of_date=target)]
    candidates = [(r.get("name"), r.get("code")) for r in rows if isinstance(r, dict)]
    if candidates:
        return candidates[:3]
    candidates = UZI_INDUSTRY_MATERIALS.get(industry)
    if candidates is None and industry:
        candidates = next((value for key, value in UZI_INDUSTRY_MATERIALS.items()
                           if key in industry or industry in key), ())
    return list(candidates or ())[:3]


def summarize_material_trends(details):
    """Match native equal-weight averaging using only observed input trends."""
    observations = []
    for row in details:
        value = row.get("trend_pct_12m")
        dates = row.get("price_history_dates_12m") or []
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or len(set(dates)) < 2):
            continue
        observations.append({"contract": row["ts_code"], "name": row["name"],
                             "start": min(dates), "end": max(dates),
                             "data_points": len(dates), "trend_pct": value})
    if not observations:
        return {}
    average = sum(row["trend_pct"] for row in observations) / len(observations)
    start = min(row["start"] for row in observations)
    end = max(row["end"] for row in observations)
    # Native takes each material's latest up-to-250 prices and averages the
    # changes. Keep that formula without claiming every series spans 12 months.
    return {"price_trend": f"区间均 {average:+.1f}%（{start}至{end}）",
            "price_trend_details": {"method": "arithmetic_mean", "value_pct": average,
                                    "basis": "each_material_observed_window",
                                    "observations": observations}}


_COMMODITY_CACHE_MAXSIZE = 512
_COMMODITY_CACHE_TTL_SECONDS = 3600.0
_COMMODITY_CACHE_LOCK = Lock()
_COMMODITY_CACHE: OrderedDict[tuple[str, str, str, str, str], dict[str, Any]] = OrderedDict()
_COMMODITY_INFLIGHT: dict[tuple[str, str, str, str, str], Event] = {}


def clear_commodity_price_cache() -> None:
    """Clear the bounded commodity/futures price cache (used between tests/runs)."""
    with _COMMODITY_CACHE_LOCK:
        _COMMODITY_CACHE.clear()
        _COMMODITY_INFLIGHT.clear()


def _cached_commodity_rows(
    q: Any,
    api: str,
    *,
    ts_code: str,
    start_date: str,
    end_date: str,
    optional: bool = True,
    paginate: bool = False,
) -> list[dict]:
    client = getattr(q, "client", None)
    if client is None or not (
        getattr(client, "enable_commodity_cache", False)
        or (
            type(client).__name__ == "TuShareClient"
            and type(client).__module__ == "research_system.adapters.vendors.tushare_client"
        )
    ):
        return q.rows(
            api,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            optional=optional,
            paginate=paginate,
        )
    source_id = str(getattr(client, "source_id", None) or "tushare")
    key = (source_id, str(ts_code), str(start_date), str(end_date), str(api))
    while True:
        with _COMMODITY_CACHE_LOCK:
            cached = _COMMODITY_CACHE.get(key)
            if cached is not None:
                if monotonic() - cached["created_at"] <= _COMMODITY_CACHE_TTL_SECONDS:
                    _COMMODITY_CACHE.move_to_end(key)
                    if isinstance(getattr(q, "interfaces", None), list):
                        q.interfaces.extend(list(cached["interfaces"]))
                    if isinstance(getattr(q, "queries", None), list):
                        q.queries.extend(deepcopy(cached["queries"]))
                    return deepcopy(cached["rows"])
                del _COMMODITY_CACHE[key]
            inflight = _COMMODITY_INFLIGHT.get(key)
            if inflight is None:
                inflight = Event()
                _COMMODITY_INFLIGHT[key] = inflight
                is_owner = True
                break
            is_owner = False
        if not is_owner:
            inflight.wait(timeout=30.0)
            # Loop once to check whether owner populated cache; if not, avoid hanging forever
            with _COMMODITY_CACHE_LOCK:
                if key not in _COMMODITY_CACHE and key not in _COMMODITY_INFLIGHT:
                    break
                if key not in _COMMODITY_CACHE and inflight.is_set():
                    break
            continue

    if not is_owner:
        return q.rows(
            api,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            optional=optional,
            paginate=paginate,
        )

    q_len_before = len(getattr(q, "queries", ()))
    e_len_before = len(getattr(q, "errors", ()))
    i_len_before = len(getattr(q, "interfaces", ()))
    try:
        rows = q.rows(
            api,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            optional=optional,
            paginate=paginate,
        )
        new_errors = list(getattr(q, "errors", ())[e_len_before:])
        if not new_errors:
            entry = {
                "created_at": monotonic(),
                "rows": deepcopy(rows),
                "queries": deepcopy(list(getattr(q, "queries", ())[q_len_before:])),
                "interfaces": list(getattr(q, "interfaces", ())[i_len_before:]),
            }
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


def fetch_weekly_inventory(q, product, exchange):
    """SHFE's reported inventory is not the separate warehouse-receipt API."""
    from .tushare_dimension_router import compact_date

    # Official fut_inv_weekly documentation only covers SHFE disclosures.
    if exchange != "SHF":
        return {}
    start = (q.target - timedelta(days=45)).strftime("%Y%m%d")
    end = q.target.strftime("%Y%m%d")
    rows = _cached_commodity_rows(q, "fut_inv_weekly", ts_code=product, start_date=start, end_date=end, optional=True)
    if len(rows) >= 3000:
        return {}
    rows = [r for r in rows if str(r.get("ts_code", "")).upper() == product
            and str(r.get("exchange", "")).upper() in ("SHFE", "SHF")
            and start <= compact_date(r.get("trade_date")) <= end]
    if not rows:
        return {}
    latest = max(compact_date(r["trade_date"]) for r in rows)
    rows = [r for r in rows if compact_date(r["trade_date"]) == latest]
    # Preserve the original table for the shared subtotal validator. It must
    # not sum warehouse rows, regional subtotals and the grand total together.
    result = {"inventory_detail": {"trade_date": parse_date_prefix_iso(latest), "ts_code": product,
                                   "exchange": "SHFE", "records": rows,
                                   "source_interface": "fut_inv_weekly",
                                   "provider": getattr(getattr(q, "client", None), "source_id", "tushare") + "_futures",
                                   "coverage_scope": "SHFE_reported_exchange_inventory"}}
    from .uzi_inventory_policy import normalize_futures_inventory_result
    normalized = normalize_futures_inventory_result(
        {"data": {"contract_code": product + "0", **result}}, as_of_date=q.target)
    data = normalized["data"]
    data.pop("contract_code")
    data["_field_provenance"] = normalized.get("field_sources") or {}
    return data


def collect_commodity_dimension(dimension, q, code, dependencies=None, historical=False, *, _coverage_out=None):
    from .tushare_dimension_router import select_visible_rows

    industry = _industry(q, code, dependencies, historical)
    candidates = _materials(industry, dependencies, q.target, historical)
    expected_contracts = [
        f"{str(nc or '').removesuffix('0').upper()}.{_EXCHANGE[str(nc or '').removesuffix('0').upper()]}"
        for _, nc in candidates
        if str(nc or "").removesuffix("0").upper() in _EXCHANGE
    ]
    details, prices, mappings = [], [], {}
    for name, native_code in candidates:
        product = str(native_code or "").removesuffix("0").upper()
        exchange = _EXCHANGE.get(product)
        if not exchange:
            continue
        continuous = f"{product}.{exchange}"
        days = 550 if dimension == "8_materials" else 140
        start = (q.target - timedelta(days=days)).strftime("%Y%m%d")
        end = q.target.strftime("%Y%m%d")
        rows = _cached_commodity_rows(q, "fut_daily", ts_code=continuous, start_date=start, end_date=end, optional=True, paginate=True)
        rows = [r for r in select_visible_rows(rows, q.target, "trade_date")
                if r.get("ts_code") == continuous and to_float(r.get("close")) is not None and to_float(r["close"]) > 0]
        rows = sorted({r["trade_date"]: r for r in rows}.values(), key=lambda r: r["trade_date"])
        rows = rows[-(250 if dimension == "8_materials" else 60):]
        inventory = fetch_weekly_inventory(q, product, exchange) if dimension == "9_futures" else {}
        if not rows:
            if inventory:
                return {"linked_contract": name, "contract_code": native_code, "ts_code": continuous,
                        **inventory}
            continue
        series = [{"date": parse_date_prefix_iso(r["trade_date"]), "price": to_float(r["close"]), "contract": continuous,
                   "name": name, "price_kind": "futures_main_continuous"} for r in rows]
        closes = [r["price"] for r in series]
        # One futures quote cannot establish an interval return. Keep the
        # selected contract and observed prices available to lower sources.
        has_interval = dimension != "9_futures" or len({r["date"] for r in series}) >= 2
        trend = (closes[-1] / closes[0] - 1) * 100 if has_interval else None
        mapping = _cached_commodity_rows(q, "fut_mapping", ts_code=continuous, start_date=start, end_date=end, optional=True)
        mapping = [r for r in select_visible_rows(mapping, q.target, "trade_date") if r.get("ts_code") == continuous]
        mappings[continuous] = {"continuous_contract": continuous, "native_code": native_code,
                                "mapping_basis": "uzi_industry_materials", "origin_type": "derived"}
        if mapping:
            mappings[continuous]["daily_mapping"] = sorted(mapping, key=lambda r: r["trade_date"])
        details.append({"name": name, "code": native_code, "ts_code": continuous,
                        "latest_price": closes[-1], "price_history_12m": closes,
                        "price_history_dates_12m": [r["date"] for r in series],
                        "latest_record_date": series[-1]["date"], "latest_record": series[-1],
                        "price_history": series, "data_points": len(series),
                        "trend_pct_12m": trend, "trend_label": f"区间 {trend:+.1f}%" if trend is not None else None,
                        "price_kind": "futures_main_continuous"})
        prices.extend(series)
        if dimension == "9_futures":
            return {"linked_contract": name, "contract_code": native_code, "ts_code": continuous,
                    **inventory,
                    "latest_price": closes[-1], "price_history_60d": closes, "prices": series,
                    "price_history_dates_60d": [r["date"] for r in series],
                    "latest_record_date": series[-1]["date"],
                    # The native fetcher calls this contract_trend, while its
                    # field registry/renderer consume price_trend. Both refer
                    # to the same already computed, cutoff-bounded series.
                    "contract_trend": f"区间 {trend:+.1f}%" if trend is not None else None,
                    "price_trend": f"区间 {trend:+.1f}%" if trend is not None else None,
                    "contract_mapping": mappings[continuous],
                    "query_window": {"start": parse_date_prefix_iso(start), "end": parse_date_prefix_iso(end)},
                    "source_note": "UZI 原料映射；期货主连价格，不代表公司实际采购价"}
    if not details:
        return {}
    if isinstance(_coverage_out, dict):
        _coverage_out["all_covered"] = bool(expected_contracts) and len(details) >= len(expected_contracts)
    return {"core_material": " / ".join(r["name"] for r in details), "materials_detail": details,
            **summarize_material_trends(details),
            "price_history_12m": details[0]["price_history_12m"], "prices": prices,
            "price_history_dates_12m": details[0]["price_history_dates_12m"],
            "latest_record_date": details[0]["latest_record_date"],
            "industry_resolved": industry,
            "exposure": {"industry": industry, "materials": [r["name"] for r in details],
                         "origin_type": "derived", "basis": "uzi_industry_materials"},
            "contract_mapping": mappings,
            "query_window": {"start": (q.target - timedelta(days=550)).isoformat(), "end": q.target.isoformat()}}


def collect_trap_inputs(q, code, dependencies=None, historical=False):
    """Supply facts to the original eight-signal scan without inventing verdicts."""
    from .tushare_dimension_router import select_visible_rows

    rows = q.rows("daily", ts_code=code, start_date=(q.target-timedelta(days=45)).strftime("%Y%m%d"),
                  end_date=q.target.strftime("%Y%m%d"), optional=True)
    rows = [r for r in select_visible_rows(rows, q.target, "trade_date") if r.get("ts_code") == code]
    financial = q.rows("fina_indicator", ts_code=code, start_date=f"{q.target.year-1}0101",
                       end_date=q.target.strftime("%Y%m%d"), optional=True)
    financial = [r for r in select_visible_rows(financial, q.target, "end_date", published=True) if r.get("ts_code") == code]
    inputs = {}
    if rows:
        inputs["price_history"] = sorted(rows, key=lambda r: r["trade_date"])
    if financial:
        inputs["financial_indicators"] = sorted(financial, key=lambda r: r["end_date"], reverse=True)
    return {"supplementary_inputs": inputs} if inputs else {}
