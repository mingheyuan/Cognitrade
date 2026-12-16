"""Industry, valuation and governance observations for one point in time."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import NamedTuple, Protocol, cast

from pandas import DataFrame

from domain_packs.finance_ashare.skills.uzi_source_snapshot.research import (
    ResearchSources,
    parse_results,
    parse_sources,
    parse_trace,
)
from research_system.adapters.akshare.pit_context import (
    AkSharePitContextAdapter,
    FixedProfile,
    IndustryContext,
)
from research_system.adapters.akshare.queries import table_error_type, table_failure
from research_system.adapters.akshare.sector import AkShareSectorAdapter
from research_system.adapters.vendors.akshare_utils import (
    normalize_value,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_execution import RESPONSE_ERRORS
from research_system.adapters.vendors.yfinance_fundamental_adapter import (
    YFinanceFundamentalAdapter,
)
from research_system.runtime.event_store import record_runtime_failure


class SnapshotQuery(NamedTuple):
    query: str
    symbol: str
    dependencies: dict[str, dict[str, object]]
    as_of_date: date | None

    def industry(self, source: ProfileSources) -> dict[str, object]:
        return source._industry_context(
            self.symbol, query=self.query, as_of_date=self.as_of_date, dependencies=self.dependencies
        )


class ProfileSources(ResearchSources, Protocol):
    def _industry_context(
        self,
        symbol: str,
        *,
        query: str,
        as_of_date: date | None,
        dependencies: dict[str, dict[str, object]],
    ) -> dict[str, object]: ...
    def _known_sector(self, industry: str) -> Mapping[str, object]: ...
    def _historical_safe_browser(
        self, *, source_ids: tuple[str, ...], symbol: str, query: str, historical: bool
    ) -> Mapping[str, object]: ...
    def _from_snapshot(
        self, snapshot: dict[str, object], facts: dict[str, object]
    ) -> dict[str, object]: ...
    def _cninfo_market_weighted_pe(
        self, *, as_of_date: date | None
    ) -> tuple[float | None, str | None, str | None]: ...
    def _structured_governance(self, symbol: str, *, as_of_date: date | None) -> dict[str, object]: ...


def parse_fields(value: object) -> dict[str, object]:
    """Read one possibly absent mapping from a provider or an archived snapshot."""
    return dict(cast(Mapping[str, object], value)) if value else {}


def parse_context_trace(context: Mapping[str, object]) -> list[dict[str, object]]:
    raw = context.get("_source_trace")
    return list(cast(Iterable[dict[str, object]], raw)) if raw else []


def historical_industry(
    source: ProfileSources,
    adapter: type[AkSharePitContextAdapter],
    symbol: str,
    as_of_date: date,
    dependencies: dict[str, dict[str, object]] | None,
) -> dict[str, object]:
    from research_system.market_data.fixed_pit_inputs import fixed_historical_profile

    fixed = fixed_historical_profile(dependencies, symbol=symbol, day=as_of_date)
    if fixed is not None:
        result = adapter().get_fixed_profile_industry_snapshot(
            symbol=symbol, as_of_date=as_of_date, fixed_profile=cast(FixedProfile, fixed)
        )
    else:
        result = adapter().get_industry_snapshot(symbol=symbol, as_of_date=as_of_date)
    industry = str(result.get("industry") or "").strip()
    return {
        **result,
        "company_info": {},
        "resolved_sector": source._known_sector(industry) if industry else {},
        "web_search": [],
        "browser_evidence": {},
    }


def domestic_profile(
    read_info: Callable[[], DataFrame],
    read_profile: Callable[[], DataFrame],
    trace: list[dict[str, object]],
) -> dict[str, object]:
    info: dict[str, object] = {}
    try:
        info_df = read_info()
        info = {
            str(row.get("item")): normalize_value(row.get("value"))
            for row in info_df.to_dict("records")
            if row.get("item")
        }
        trace.append(
            {
                "source_id": "em_data",
                "status": "available" if info else "no_data",
            }
        )
    except RESPONSE_ERRORS as exc:
        record_runtime_failure("snapshots.company_info", exc)
        trace.append(
            {
                "source_id": "em_data",
                "status": "provider_unavailable",
                "error_type": table_error_type(table_failure(exc)),
            }
        )
    if info.get("行业") or info.get("所属行业"):
        return info
    try:
        profile = read_profile()
        profile_info = (
            {str(key): normalize_value(value) for key, value in profile.iloc[0].to_dict().items()}
            if profile is not None and not profile.empty
            else {}
        )
        info = {**profile_info, **info}
        trace.append({"source_id": "cninfo", "status": "available" if profile_info else "no_data"})
    except RESPONSE_ERRORS as exc:
        record_runtime_failure("snapshots.company_profile", exc)
        trace.append(
            {
                "source_id": "cninfo",
                "status": "provider_unavailable",
                "error_type": table_error_type(table_failure(exc)),
            }
        )
    return info


def foreign_profile(
    symbol: str, adapter: type[YFinanceFundamentalAdapter], trace: list[dict[str, object]]
) -> dict[str, object]:
    info: dict[str, object] = {}
    try:
        foreign = adapter().get_fundamental_snapshot(symbol=symbol)
        info = parse_fields(foreign.get("info"))
        trace.append(
            {
                "source_id": "yfinance",
                "status": "available" if info else "no_data",
            }
        )
    except Exception as exc:  # noqa: BLE001 - The overseas company profile comes from an external provider.
        record_runtime_failure("snapshots.foreign_profile", exc)
        trace.append(
            {
                "source_id": "yfinance",
                "status": "provider_unavailable",
                "error_type": exc.__class__.__name__,
            }
        )
    return info


def project_industry(
    source: ProfileSources,
    symbol: str,
    query: str,
    domestic: bool,
    info: dict[str, object],
    trace: list[dict[str, object]],
    sector: type[AkShareSectorAdapter],
) -> dict[str, object]:
    industry = str(
        info.get("行业") or info.get("所属行业") or info.get("industry") or info.get("sector") or ""
    ).strip()
    search = source._safe_search(query=f"{query or symbol} 所属行业 行业分析", dimension="industry")
    browser = source._safe_browser(
        source_ids=("iwencai", "legulegu"), symbol=symbol, query=query or symbol
    )
    results = parse_results(search)
    evidence = parse_sources(browser, "evidence")
    available = bool(results or evidence)
    if not industry:
        return {
            "industry": None,
            "web_search": results,
            "browser_evidence": evidence,
            "availability": "available" if available else "data_gap",
            "data_gap": [] if available else ["industry_missing"],
            "degrade_reason": None if available else "industry_missing",
            "_source": {"vendor": "ddgs", "provider_id": "ddgs_industry", "source_id": "ddgs"},
            "_source_trace": [*trace, *parse_trace(search), *parse_trace(browser)],
        }
    resolved = source._known_sector(industry)
    if not resolved:
        try:
            resolved = sector().resolve_sector(query=industry)
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.resolve_sector", exc)
            resolved = {}
    return {
        "industry": industry,
        "company_info": info,
        "resolved_sector": resolved,
        "web_search": results,
        "browser_evidence": evidence,
        "availability": "available",
        "_source": {
            "vendor": "akshare" if domestic else "yfinance",
            "provider_id": "akshare_industry" if domestic else "yfinance_industry",
            "source_id": next(
                (str(row.get("source_id")) for row in trace if row.get("status") == "available"),
                "em_data" if domestic else "yfinance",
            ),
        },
        "_source_trace": [
            *trace,
            *parse_trace(search),
            *parse_trace(browser),
        ],
    }


class _BoundedRows(Protocol):
    def __call__(
        self, rows: list[dict[str, object]], *, as_of_date: date, window_days: int
    ) -> list[dict[str, object]]: ...


def _governance_rows(
    frame: DataFrame | None, code: str, as_of_date: date | None, bounded: _BoundedRows
) -> tuple[str, list[dict[str, object]]]:
    # SDK versions can return a missing or incomplete table for a given endpoint.
    if frame is None or getattr(frame, "empty", True):
        return "no_data", []
    symbol_column = next(
        (column for column in frame.columns if str(column) in {"股票代码", "证券代码", "代码"}),
        None,
    )
    if symbol_column is None:
        return "parse_failed", []
    normalized_codes = (
        frame[symbol_column]
        .astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.extract(r"(\d+)", expand=False)
        .fillna("")
        .str.zfill(6)
    )
    rows = frame[normalized_codes == code].head(20).to_dict("records")
    normalized_rows = [{str(key): normalize_value(value) for key, value in row.items()} for row in rows]
    if as_of_date is not None:
        normalized_rows = bounded(
            normalized_rows,
            as_of_date=as_of_date,
            window_days=365,
        )
    return "available", normalized_rows


def collect_governance_tables(
    code: str,
    as_of_date: date | None,
    endpoints: tuple[tuple[str, Callable[[], DataFrame], str], ...],
    read_table: Callable[[Callable[[], DataFrame]], DataFrame | None],
    bounded: _BoundedRows,
) -> dict[str, object]:
    company_pledge_statistics: list[dict[str, object]] = []
    insider: list[dict[str, object]] = []
    coverage: dict[str, str] = {}
    trace: list[dict[str, object]] = []
    for source_id, loader, field in endpoints:
        try:
            status, rows = _governance_rows(read_table(loader), code, as_of_date, bounded)
            coverage[field] = status
            if status != "available":
                trace.append({"source_id": source_id, "status": status})
                continue
            if field == "company_pledge_statistics":
                company_pledge_statistics = rows
            else:
                insider = rows
            trace.append({"source_id": source_id, "status": status, "count": len(rows)})
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.governance", exc)
            coverage[field] = "provider_unavailable"
            trace.append(
                {
                    "source_id": source_id,
                    "status": "provider_unavailable",
                    "error_type": table_error_type(table_failure(exc)),
                }
            )
    complete = all(
        coverage.get(field) == "available"
        for field in ("company_pledge_statistics", "insider_trades_1y")
    )
    if company_pledge_statistics or insider:
        observation_status = "verified_non_empty" if complete else "partially_verified_non_empty"
    elif complete:
        observation_status = "verified_empty"
    elif any(status == "available" for status in coverage.values()):
        observation_status = "partially_verified_empty"
    else:
        observation_status = "unverified_empty"
    return {
        "company_pledge_statistics": company_pledge_statistics,
        "insider_trades_1y": insider,
        "observation_status": observation_status,
        "source_coverage": coverage,
        "source_trace": trace,
    }


def collect_valuation(
    self: ProfileSources,
    request: SnapshotQuery,
    market_snapshot: dict[str, object],
    router: type[MarketRouter],
) -> dict[str, object]:
    query, symbol, dependencies, as_of_date = request
    market_facts = parse_fields(market_snapshot.get("facts"))
    market = parse_fields(market_facts.get("market_overview"))
    valuation = parse_fields(market.get("valuation"))
    valuation["history"] = list(cast(Iterable[object], market.get("valuation_history") or []))
    industry_context = self._industry_context(
        symbol, query=query, as_of_date=as_of_date, dependencies=dependencies
    )
    industry = str(industry_context.get("industry") or "").strip()
    route = router().classify(symbol=symbol, query=query)
    market_pe, pe_date, pe_column = (
        self._cninfo_market_weighted_pe(as_of_date=as_of_date)
        if route.market == "cn_equity"
        else (None, None, None)
    )
    browser = (
        {"evidence": {}, "source_trace": []}
        if as_of_date is not None
        else self._safe_browser(source_ids=("legulegu",), symbol=symbol, query=query)
    )
    gaps: list[str] = []
    if market_pe is not None:
        valuation["industry_pe"] = market_pe
        valuation["industry_pe_fallback_reason"] = (
            f"行业 {industry} 未匹配 · 使用 cninfo 市场加权均值"
            if industry
            else "basic.industry 缺失 · 使用 cninfo 市场加权均值"
        )
        valuation["industry_pe_source"] = {
            "provider": "cninfo_via_akshare",
            "date": pe_date,
            "column": pe_column,
            "scope": "market_weighted_average",
        }
    else:
        gaps.append("industry_pe_fallback_missing")
    availability = "available" if valuation and not gaps else "degraded" if valuation else "data_gap"
    return self._from_snapshot(
        market_snapshot,
        {
            "valuation": valuation,
            "industry": industry or None,
            "browser_evidence": parse_sources(browser, "evidence"),
            "availability": availability,
            "data_gap": gaps if valuation else ["valuation_snapshot_missing", *gaps],
            "degrade_reason": gaps[0] if gaps else None,
            "_source_trace": [
                *parse_trace(market_snapshot),
                *parse_trace(browser),
            ],
        },
    )


def collect_governance(
    self: ProfileSources, request: SnapshotQuery, fundamental: dict[str, object]
) -> dict[str, object]:
    query, symbol, _, as_of_date = request
    facts = parse_fields(fundamental.get("facts"))
    structured = self._structured_governance(symbol, as_of_date=as_of_date)
    result = {
        "info": parse_fields(facts.get("info")),
        "banking_metrics": parse_fields(facts.get("banking_metrics")),
        "bank_peer_comparison": parse_fields(facts.get("bank_peer_comparison")),
        "company_pledge_statistics": structured["company_pledge_statistics"],
        "insider_trades_1y": structured["insider_trades_1y"],
        "observation_status": structured["observation_status"],
        "source_coverage": structured["source_coverage"],
    }
    search = (
        {"results": [], "source_trace": []}
        if as_of_date is not None
        else self._safe_search(
            query=f"{query} 公司治理 股权质押 违规 减持",
            dimension="governance",
        )
    )
    browser = (
        {"evidence": {}, "source_trace": []}
        if as_of_date is not None
        else self._safe_browser(
            source_ids=("ths_f10", "xueqiu_f10"),
            symbol=symbol,
            query=query,
        )
    )
    result["governance_evidence"] = parse_results(search)
    result["browser_evidence"] = parse_sources(browser, "evidence")
    structured_verified = structured["observation_status"] in {
        "verified_empty",
        "verified_non_empty",
    }
    qualitative_available = bool(result["governance_evidence"] or result["browser_evidence"])
    available = structured_verified or qualitative_available
    return self._from_snapshot(
        fundamental,
        {
            **result,
            "availability": "available"
            if available
            else "degraded"
            if any(result.values())
            else "data_gap",
            "data_gap": [] if available else ["governance_structured_observation_missing"],
            "degrade_reason": None if available else "governance_structured_observation_missing",
            "_source_trace": [
                *parse_trace(fundamental),
                *cast(list[dict[str, object]], structured["source_trace"]),
                *parse_trace(search),
                *parse_trace(browser),
            ],
        },
    )


def collect_chain(
    self: ProfileSources,
    request: SnapshotQuery,
    adapter: type[AkSharePitContextAdapter],
    sector_adapter: type[AkShareSectorAdapter],
) -> dict[str, object]:
    query, symbol, dependencies, as_of_date = request
    context = self._industry_context(
        symbol, query=query, as_of_date=as_of_date, dependencies=dependencies
    )
    if as_of_date is not None:
        return adapter().get_chain_snapshot(
            symbol=symbol,
            as_of_date=as_of_date,
            industry_context=cast(IndustryContext, context),
        )
    resolved = parse_fields(context.get("resolved_sector"))
    sector: dict[str, object] = {}
    if context.get("industry"):
        try:
            sector = sector_adapter().get_sector_snapshot(
                query=str(context.get("industry") or symbol),
                sector_name=str(resolved.get("sector_name") or ""),
                sector_type=str(resolved.get("sector_type") or "industry"),
            )
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.chain_sector", exc)
            sector = {}
    search = self._historical_safe_search(
        query=f"{query} 产业链 上游 下游 供应商 客户",
        dimension="chain",
        historical=as_of_date is not None,
    )
    browser = self._historical_safe_browser(
        source_ids=("iwencai", "ths_f10"),
        symbol=symbol,
        query=query,
        historical=as_of_date is not None,
    )
    available = bool(sector or search.get("results") or browser.get("evidence"))
    return {
        "industry": context.get("industry"),
        "resolved_sector": resolved,
        "chain_snapshot": sector,
        "web_search": parse_results(search),
        "browser_evidence": parse_sources(browser, "evidence"),
        "availability": "available" if available else "data_gap",
        "data_gap": [] if available else ["chain_snapshot_missing"],
        "_source": {
            "vendor": "uzi_chain",
            "provider_id": "uzi_chain_multi",
            "source_id": "em_data" if sector else "ddgs",
        },
        "_source_trace": [
            *parse_context_trace(context),
            *parse_trace(search),
            *parse_trace(browser),
        ],
    }
