"""TuShare-first acquisition at the native UZI boundary.

This is a data adapter, not a replacement for UZI's field contracts. Supported
interfaces may cover only part of a dimension: absent fields stay absent and the
caller enriches them from the remaining providers without replacing prior data.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import count
from time import monotonic
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.capital_flow import collect_capital_flow
from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import tushare_code
from research_system.adapters.tushare.observations import (
    compact_date,
    has_data,
    select_visible_rows,
)
from research_system.adapters.tushare.ownership import (
    collect_fund_holders,
    collect_governance,
)
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.tushare.selection import PreferredObservations
from research_system.adapters.tushare.session import DimensionQueries
from research_system.adapters.tushare.snapshots import (
    collect_adapter_snapshot,
    collect_industry,
    collect_valuation,
)
from research_system.adapters.vendors.provider_execution import safe_provider_error_type
from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix_iso
from research_system.configuration import Settings

Row = dict[str, object]
_Dependencies = dict[str, object] | None
_STOCK = re.compile(r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?")

__all__ = [
    "SUPPORTED_DIMENSIONS",
    "DimensionQueries",
    "collect_capital_flow",
    "collect_fund_holders",
    "collect_governance",
    "collect_industry",
    "collect_preferred_dimension",
]

_LOGGER = logging.getLogger("research_system.adapters.vendors.tushare_dimension_router")
_FAILURES = count(1)

# Every collection dimension passes through the same source policy. A source
# may contribute only some fields; the existing lower sources fill the rest.
SUPPORTED_DIMENSIONS = {
    "0_basic": "market",
    "1_financials": "fundamental",
    "2_kline": "kline",
    "6_research": "research",
    "7_industry": "industry",
    "10_valuation": "valuation",
    "11_governance": "governance",
    "12_capital_flow": "capital_flow",
    "16_lhb": "lhb",
    "fund_holders": "fund_holders",
    "6_fund_holders": "fund_holders",
    "3_macro": "macro",
    "4_peers": "peers",
    "5_chain": "chain",
    "8_materials": "materials",
    "9_futures": "futures",
    "13_policy": "policy",
    "14_moat": "moat",
    "15_events": "events",
    "17_sentiment": "sentiment",
    "18_trap": "trap",
    "19_contests": "contests",
    "similar_stocks": "similar_stocks",
}


def _basic(q: DimensionQueries, ticker: str, historical: bool) -> Row:
    from research_system.adapters.tushare.numeric import enrich_basic

    rows = q.rows(
        "daily_basic",
        ts_code=ticker,
        start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
        end_date=q.target.strftime("%Y%m%d"),
        optional=True,
    )
    rows = select_visible_rows(rows, q.target, "trade_date")
    latest = max(rows, key=lambda row: cast(str, row["trade_date"])) if rows else {}
    data: Row = {
        "code": ticker.split(".", 1)[0],
        "price": to_float(latest.get("close")),
        "pe_ttm": to_float(latest.get("pe_ttm")),
        "pb": to_float(latest.get("pb")),
        "market_cap_raw": scaled_float(latest.get("total_mv"), 10000),
        "circulating_cap_raw": scaled_float(latest.get("circ_mv"), 10000),
        "total_shares": scaled_float(latest.get("total_share"), 10000),
        "observed_at": parse_date_prefix_iso(latest["trade_date"]) + "T15:00:00+08:00"
        if latest
        else None,
        "currency": "CNY",
    }
    basic = _add_profile(data, q, ticker, historical)
    industry = collect_industry(q, ticker)
    if industry:
        data.update(
            {
                key: industry[key]
                for key in ("industry", "classification_version", "industry_code")
            }
        )
    indicators = _add_latest_eps(data, q, ticker)
    data["_tushare_daily_basic"] = latest
    data["_tushare_stock_basic"] = basic[0] if basic else {}
    data["_tushare_indicator_rows"] = indicators
    data = enrich_basic(q, ticker, historical, data)
    return (
        data
        if any(
            has_data(data.get(k))
            for k in (
                "name",
                "price",
                "industry",
                "pe_ttm",
                "pb",
                "eps",
                "listed_date",
                "full_name",
                "actual_controller",
            )
        )
        else {}
    )


def _add_profile(data: Row, q: DimensionQueries, ticker: str, historical: bool) -> Rows:
    basic = q.rows(
        "stock_basic",
        ts_code=ticker,
        fields="ts_code,name,fullname,enname,list_date,act_name",
        optional=True,
    )
    if basic:
        data["listed_date"] = parse_date_prefix_iso(basic[0].get("list_date"))
        # Keep these low-frequency profile fields, as the native UZI fetcher
        # does. Historical quote/name/classification filtering is unchanged.
        data.update(
            full_name=basic[0].get("fullname"),
            actual_controller=basic[0].get("act_name"),
        )
        if not historical:
            data["name"] = basic[0].get("name")
    if historical:
        names = q.rows("namechange", ts_code=ticker, optional=True)
        bound = q.target.strftime("%Y%m%d")
        names = [
            r
            for r in names
            if compact_date(r.get("start_date")) <= bound
            and (not r.get("end_date") or compact_date(r["end_date"]) >= bound)
            and r.get("ann_date")
            and compact_date(r["ann_date"]) <= bound
        ]
        if names:
            data["name"] = max(
                names, key=lambda r: cast(str, r.get("start_date", ""))
            ).get("name")
    return basic


def _add_latest_eps(data: Row, q: DimensionQueries, ticker: str) -> Rows:
    indicators = q.rows(
        "fina_indicator",
        ts_code=ticker,
        start_date=f"{q.target.year - 2}0101",
        end_date=q.target.strftime("%Y%m%d"),
        fields="ts_code,ann_date,end_date,eps,bps",
        optional=True,
    )
    indicators = select_visible_rows(indicators, q.target, "end_date", published=True)
    if indicators:
        latest_indicator = max(
            indicators,
            key=lambda row: (str(row.get("end_date")), str(row.get("ann_date"))),
        )
        data["eps"] = to_float(latest_indicator.get("eps"))
    return indicators


def _parse_report_key(row: Row) -> tuple[str, ...]:
    return tuple(
        str(row.get(key) or "")
        for key in ("report_date", "org_name", "report_title", "author_name")
    )


def _mean_forecast(rows: Rows, field: str, quarter: str, digits: int) -> float | None:
    forecast = {
        _parse_report_key(row): row
        for row in rows
        if str(row.get("quarter")) == quarter
    }
    values = [to_float(row.get(field)) for row in forecast.values()]
    positive = [value for value in values if value is not None and value > 0]
    return round(sum(positive) / len(positive), digits) if positive else None


def _research(q: DimensionQueries, ticker: str) -> Row:
    start = q.target - timedelta(days=365)
    rows = select_visible_rows(
        q.rows(
            "report_rc",
            ts_code=ticker,
            start_date=start.strftime("%Y%m%d"),
            end_date=q.target.strftime("%Y%m%d"),
            paginate=True,
            optional=True,
        ),
        q.target,
        "report_date",
    )
    rows = [
        row
        for row in rows
        if compact_date(row.get("report_date")) >= start.strftime("%Y%m%d")
    ]
    from research_system.adapters.tushare.research import enrich_research

    return enrich_research(
        q, ticker, _summarize_reports(rows, q.target) if rows else {}
    )


def _summarize_reports(rows: Rows, target: date) -> Row:
    unique = {
        _parse_report_key(row): row
        for row in sorted(rows, key=lambda r: str(r.get("quarter", "")))
    }
    reports = sorted(
        unique.values(), key=lambda row: str(row["report_date"]), reverse=True
    )
    ratings = Counter(
        str(row["rating"]) for row in reports if has_data(row.get("rating"))
    )
    brokers = sorted(
        {str(row["org_name"]) for row in reports if has_data(row.get("org_name"))}
    )
    forecast_year = target.year
    eps, pe = (
        _mean_forecast(rows, "eps", f"{forecast_year}Q4", 2),
        _mean_forecast(rows, "pe", f"{forecast_year}Q4", 1),
    )
    recent = [
        {
            "date": parse_date_prefix_iso(r["report_date"]),
            "title": r.get("report_title"),
            "broker": r.get("org_name"),
            "rating": r.get("rating"),
            "author": r.get("author_name"),
        }
        for r in reports[:10]
    ]
    data: Row = {
        "report_count": len(reports),
        "coverage": f"{len(brokers)} 家",
        "coverage_count": len(brokers),
        "rating_distribution": dict(ratings),
        "brokers": brokers,
        "recent_reports": recent,
        "reports": reports,
        f"consensus_eps_{forecast_year}": eps,
        f"consensus_pe_{forecast_year}": pe,
        f"consensus_eps_{forecast_year + 1}": _mean_forecast(
            rows, "eps", f"{forecast_year + 1}Q4", 2
        ),
        "forecast_year": forecast_year,
    }
    data["query_window"] = {
        "start": (target - timedelta(days=365)).isoformat(),
        "end": target.isoformat(),
    }
    if ratings:
        data["buy_rating_pct"] = round(
            sum(
                count
                for rating, count in ratings.items()
                if "买入" in rating or "增持" in rating
            )
            / sum(ratings.values())
            * 100
        )
        data["rating"] = " / ".join(
            f"{rating} {count}" for rating, count in ratings.items()
        )
    if eps is not None and pe is not None:
        data["target_price_avg"] = round(eps * pe, 2)
        data["target_price_basis"] = (
            f"{forecast_year}Q4 consensus EPS × PE; calculated estimate, not broker target quote"
        )
    data["_tushare_report_rows"] = rows
    return data


@dataclass(frozen=True)
class _Endpoint:
    source: str
    token: str = field(repr=False)
    url: str | None


@dataclass(frozen=True)
class _Request:
    dimension: str
    code: str
    market: str
    target: date
    historical: bool
    dependencies: _Dependencies
    settings: Settings = field(repr=False)


class _SkillSnapshot(TypedDict):
    source: Row
    source_trace: Rows
    facts: Row
    field_sources: Row


def _parse_ticker(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _parse_cutoff(dependencies: _Dependencies) -> datetime | str | None:
    return (
        cast(datetime | str | None, dependencies.get("_tushare_cutoff_at"))
        if dependencies
        else None
    )


def _collect_skill(
    dimension: str,
    ticker: str,
    target: date | None,
    settings: Settings,
    dependencies: _Dependencies,
    attempts: Rows,
) -> Row:
    from research_system.adapters.finance import finance
    from research_system.adapters.vendors.provider_registry import (
        VendorProviderRegistry,
    )

    # Both installed skills return VerifiedSnapshot.model_dump even on a data gap.
    registry = VendorProviderRegistry(settings)
    if dimension == "12_capital_flow":
        skill = finance.dimensions.capital_flow(registry)
        response = skill.run(
            query="资金流",
            symbol=ticker,
            as_of_date=target,
            cutoff_at=cast(datetime | None, _parse_cutoff(dependencies)),
        )
    else:
        response = finance.dimensions.lhb(registry).run(
            query="龙虎榜",
            symbol=ticker,
            as_of_date=target,
            dependencies=cast(dict[str, Row] | None, dependencies),
        )
    snapshot = cast(_SkillSnapshot, response)
    attempts.extend(snapshot["source_trace"])
    facts = snapshot["facts"]
    if dimension == "12_capital_flow":
        # The native field contract can still fill holes without replacing margin coverage.
        facts = {
            key: value
            for key, value in facts.items()
            if key not in {"availability", "message", "data_gap"}
        }
    result: Row = {
        "data": facts,
        "source": snapshot["source"]["source_id"],
        "_source": snapshot["source"],
        "field_sources": snapshot["field_sources"],
        "_source_trace": list(attempts),
    }
    if dimension == "12_capital_flow":
        result["_pipeline"] = {"quality": "partial"}
    elif facts.get("availability") != "available":
        # A failure envelope prevents the older sell-only leaf from supplying seat counts.
        result["error"] = "LHB observation coverage is incomplete"
    return result


def _configured_endpoints(settings: Settings) -> list[_Endpoint]:
    endpoints = []
    if settings.tushare_proxy_token and settings.tushare_proxy_url:
        endpoints.append(
            _Endpoint(
                "tushare_proxy",
                settings.tushare_proxy_token,
                settings.tushare_proxy_url,
            )
        )
    if settings.tushare_token:
        endpoints.append(_Endpoint("tushare", settings.tushare_token, None))
    return endpoints


def _record_unsupported(
    dimension: str, suffix: str | None, endpoints: list[_Endpoint], attempts: Rows
) -> None:
    reason = (
        "unknown_dimension"
        if not suffix
        else "no_equivalent_api"
        if dimension == "19_contests"
        else "market_not_supported"
    )
    for endpoint in endpoints:
        attempts.append(
            {
                "source_id": endpoint.source,
                "provider_id": f"{endpoint.source}_{suffix or dimension}",
                "status": "not_supported",
                "dimension": dimension,
                "reason": reason,
            }
        )


def _timing_meta(started: float) -> Row:
    meta: Row = {"elapsed_ms": round((monotonic() - started) * 1000.0, 1)}
    try:
        from research_system.adapters.finance import finance

        deadline = finance.native_sources.SOURCE_DEADLINE.get()
        if deadline is not None:
            meta["wave_deadline_remaining_s"] = round(float(deadline) - monotonic(), 2)
    except (ImportError, LookupError, ValueError, TypeError, OverflowError) as exc:
        _LOGGER.warning(
            "tushare.timing deadline unavailable type=%s", type(exc).__name__
        )
    return meta


def _governance_deadline(source: str) -> float:
    from research_system.adapters.vendors.uzi_request_timeout import (
        remaining_request_budget,
    )

    remaining = remaining_request_budget()
    source_limit = 45.0 if source == "tushare_proxy" else 30.0
    # Reserve time for CNINFO PDF review and serialization inside the worker deadline.
    budget = (
        min(source_limit, max(0.0, remaining - 100.0))
        if remaining is not None
        else source_limit
    )
    try:
        from research_system.adapters.finance import finance

        deadline = finance.native_sources.SOURCE_DEADLINE.get()
        if deadline is not None:
            budget = min(
                budget,
                28.0 if source == "tushare_proxy" else 20.0,
                max(0.0, deadline - monotonic() - 55.0),
            )
    except (ImportError, LookupError, ValueError, TypeError, OverflowError) as exc:
        _LOGGER.warning(
            "tushare.governance deadline unavailable type=%s", type(exc).__name__
        )
    return monotonic() + budget


def _open_queries(
    request: _Request, endpoint: _Endpoint, managed_valuation: bool
) -> DimensionQueries:
    client = create_tushare_client(
        endpoint.token,
        endpoint=endpoint.url,
        timeout=request.settings.tushare_request_timeout_seconds,
        source_id=endpoint.source,
    )
    query = DimensionQueries(client, request.target)
    query.cutoff_at = _parse_cutoff(request.dependencies)
    if request.dimension == "11_governance":
        query.deadline = _governance_deadline(endpoint.source)
    if managed_valuation:
        # Leave time for the final CNInfo source even when both endpoints are slow.
        from research_system.adapters.vendors.uzi_request_timeout import (
            remaining_request_budget,
        )

        remaining = remaining_request_budget()
        budget = (
            min(12.0, max(0.0, remaining - 10.5)) if remaining is not None else 12.0
        )
        query.deadline = min(query.deadline, monotonic() + budget)
    return query


def _collect_context(
    request: _Request, query: DimensionQueries, coverage: dict[str, bool]
) -> Row:
    dimension, code, historical = request.dimension, request.code, request.historical
    if dimension in {"3_macro", "4_peers", "5_chain", "14_moat", "similar_stocks"}:
        from research_system.adapters.tushare.context import collect_context_dimension

        return collect_context_dimension(
            dimension,
            query,
            code,
            dependencies=request.dependencies,
            historical=historical,
        )
    if dimension in {"13_policy", "15_events", "17_sentiment"}:
        from research_system.adapters.tushare.text import collect_text_dimension

        return collect_text_dimension(
            dimension,
            query,
            code,
            dependencies=request.dependencies,
            historical=historical,
        )
    from research_system.adapters.tushare.commodity import (
        collect_commodity_dimension,
        collect_trap_inputs,
    )

    inputs = cast(dict[str, Row] | None, request.dependencies)
    if dimension == "18_trap":
        return collect_trap_inputs(
            query, code, dependencies=inputs, historical=historical
        )
    return collect_commodity_dimension(
        dimension,
        query,
        code,
        dependencies=inputs,
        historical=historical,
        _coverage_out=coverage,
    )


def _collect_dimension(
    request: _Request,
    endpoint: _Endpoint,
    query: DimensionQueries,
    coverage: dict[str, bool],
) -> Row:
    dimension, code, historical = request.dimension, request.code, request.historical
    if request.market != "A":
        from research_system.adapters.tushare.foreign_equity import (
            collect_foreign_dimension,
        )

        return collect_foreign_dimension(
            dimension, query, code, request.market, historical
        )
    if dimension == "0_basic":
        return _basic(query, code, historical)
    if dimension == "10_valuation":
        return collect_valuation(query, code)
    if dimension == "6_research":
        return _research(query, code)
    if dimension == "7_industry":
        return collect_industry(query, code)
    if dimension == "11_governance":
        return collect_governance(query, code, historical)
    if dimension in {"fund_holders", "6_fund_holders"}:
        return collect_fund_holders(query, code, historical=historical)
    if dimension in {
        "3_macro",
        "4_peers",
        "5_chain",
        "14_moat",
        "similar_stocks",
        "13_policy",
        "15_events",
        "17_sentiment",
        "8_materials",
        "9_futures",
        "18_trap",
    }:
        return _collect_context(request, query, coverage)
    data = collect_adapter_snapshot(
        dimension,
        code,
        endpoint.token,
        endpoint.url,
        request.settings.tushare_request_timeout_seconds,
        endpoint.source,
        request.target,
    )
    if dimension == "2_kline":
        query.interfaces.extend(("daily", "adj_factor"))
        from research_system.adapters.tushare.kline import enrich_kline

        data = enrich_kline(query, code, data)
    return data


def _record_observation(
    selection: PreferredObservations,
    source: str,
    provider_id: str,
    query: DimensionQueries,
    data: Row,
    started: float,
    coverage: dict[str, bool],
    attempts: Rows,
) -> bool:
    data, provenance = selection.prepare(data)
    identity = {"source_id": source, "provider_id": provider_id}
    if not any(has_data(value) for value in data.values()):
        attempts.append(
            {
                **identity,
                "status": "provider_unavailable" if query.errors else "no_data",
                "interfaces": sorted(set(query.interfaces)),
                "interface_errors": query.errors,
                "queries": query.queries,
                **_timing_meta(started),
            }
        )
        return False
    if data.get("observation_status") == "verified_empty":
        attempts.append(
            {
                **identity,
                "status": "available",
                "coverage": "verified_empty",
                **_timing_meta(started),
            }
        )
        return selection.accept_empty(data, source, provider_id)
    selection.merge(data, provenance, source, provider_id)
    attempt: Row = {
        **identity,
        "status": "available",
        "coverage": "partial",
        "interfaces": sorted(set(query.interfaces)),
        "interface_errors": query.errors,
        "queries": query.queries,
        **_timing_meta(started),
    }
    if data.get("query_window"):
        attempt["query_window"] = data["query_window"]
    attempts.append(attempt)
    if selection.managed_valuation and selection.valuation_complete():
        attempts[-1]["coverage"] = "full"
        return True
    if selection.dimension == "9_futures":
        return all(
            has_data(selection.facts.get(key))
            for key in ("linked_contract", "price_trend", "inventory")
        )
    if selection.dimension == "8_materials" and coverage.get("all_covered"):
        return all(
            has_data(selection.facts.get(key))
            for key in ("core_material", "price_trend")
        )
    return False


def _collect_endpoints(
    request: _Request,
    endpoints: list[_Endpoint],
    suffix: str,
    selection: PreferredObservations,
    attempts: Rows,
) -> Row | None:
    for endpoint in endpoints:
        source = endpoint.source
        provider_id = f"{source}_{suffix}"
        started = monotonic()
        try:
            query = _open_queries(request, endpoint, selection.managed_valuation)
            coverage: dict[str, bool] = {}
            data = _collect_dimension(request, endpoint, query, coverage)
            if _record_observation(
                selection, source, provider_id, query, data, started, coverage, attempts
            ):
                break
        except Exception as exc:  # noqa: BLE001 - isolate each dimension source so the next one can supply missing facts
            _LOGGER.error(
                "tushare.dimension failed type=%s count=%d",
                type(exc).__name__,
                next(_FAILURES),
            )
            attempts.append(
                {
                    "source_id": source,
                    "provider_id": provider_id,
                    "status": "provider_unavailable",
                    "error_type": safe_provider_error_type(exc),
                    **_timing_meta(started),
                }
            )
    return selection.snapshot(request.code, request.market, suffix, attempts)


def collect_preferred_dimension(
    dimension: str,
    ticker: str,
    *,
    as_of_date: date | str | None = None,
    settings: Settings | None = None,
    dependencies: _Dependencies = None,
    trace: Rows | None = None,
) -> Row | None:
    settings = settings if settings is not None else Settings.from_env()
    attempts = trace if trace is not None else []
    as_of = (
        date.fromisoformat(str(as_of_date)[:10])
        if isinstance(as_of_date, str)
        else as_of_date
    )
    if dimension == "16_lhb":
        return _collect_skill(
            dimension, ticker, as_of, settings, dependencies, attempts
        )
    raw = _parse_ticker(ticker)
    valid_stock = bool(_STOCK.fullmatch(raw))
    if dimension == "12_capital_flow" and valid_stock:
        return _collect_skill(
            dimension, ticker, as_of, settings, dependencies, attempts
        )

    endpoints = _configured_endpoints(settings)
    target = as_of if as_of is not None else date.today()
    managed_valuation = dimension == "10_valuation" and valid_stock
    managed_governance = dimension == "11_governance" and valid_stock
    if not endpoints and not (managed_valuation or managed_governance):
        return None
    if (managed_valuation or dimension == "11_governance") and as_of_date is None:
        target = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    from research_system.adapters.tushare.foreign_equity import classify_foreign_ticker

    foreign = classify_foreign_ticker(raw) if not valid_stock else None
    suffix = SUPPORTED_DIMENSIONS.get(dimension)
    supported = valid_stock or (
        foreign is not None
        and dimension in {"0_basic", "1_financials", "2_kline", "10_valuation"}
    )
    if not suffix or not supported or dimension == "19_contests":
        _record_unsupported(dimension, suffix, endpoints, attempts)
        return None
    market, code = foreign if foreign is not None else ("A", tushare_code(raw))
    request = _Request(
        dimension, code, market, target, as_of_date is not None, dependencies, settings
    )
    selection = PreferredObservations(
        dimension, target, managed_valuation, managed_governance
    )
    return _collect_endpoints(request, endpoints, suffix, selection, attempts)
