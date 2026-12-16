"""Report, benchmark and risk news collection for one snapshot request."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Literal, Protocol, cast

from research_system.adapters.akshare.catalyst import (
    AkShareCatalystAdapter,
    describe_disclosure_error,
)
from research_system.adapters.akshare.sector import AkShareSectorAdapter
from research_system.adapters.vendors.provider_execution import RESPONSE_ERRORS
from research_system.runtime.event_store import record_runtime_failure


class ResearchSources(Protocol):
    def _bounded_rows(
        self, rows: list[dict[str, object]], *, as_of_date: date, window_days: int
    ) -> list[dict[str, object]]: ...
    def _safe_search(self, *, query: str, dimension: str) -> Mapping[str, object]: ...
    def _historical_safe_search(
        self, *, query: str, dimension: str, historical: bool
    ) -> Mapping[str, object]: ...
    def _safe_browser(
        self, *, source_ids: tuple[str, ...], symbol: str, query: str
    ) -> Mapping[str, object]: ...
    def _safe_news(self, *, symbol: str, name: str) -> Mapping[str, object]: ...
    def _safe_hottrend(self, *, name: str, symbol: str) -> Mapping[str, object]: ...


def _parse_trace(response: Mapping[str, object]) -> list[dict[str, object]]:
    trace = response.get("source_trace")
    return list(cast(list[dict[str, object]], trace)) if trace else []


def _parse_results(response: Mapping[str, object]) -> list[dict[str, object]]:
    rows = response.get("results")
    return cast(list[dict[str, object]], rows) if rows else []


def _parse_sources(
    response: Mapping[str, object], key: Literal["evidence", "sources"]
) -> dict[str, object]:
    sources = response.get(key)
    return cast(dict[str, object], sources) if sources else {}


def _catalyst_rows(
    source: ResearchSources,
    adapter: type[AkShareCatalystAdapter],
    symbol: str,
    as_of_date: date | None,
    kind: Literal["reports", "news"],
) -> tuple[list[dict[str, object]], dict[str, object]]:
    try:
        client = adapter()
        if kind == "news":
            rows = client.get_symbol_news(symbol=symbol, limit=50 if as_of_date is not None else 10)
        elif as_of_date is None:
            rows = client.get_symbol_research_reports(symbol=symbol, limit=10)
        else:
            rows = client.get_symbol_research_reports(symbol=symbol, limit=50, as_of_date=as_of_date)
        if as_of_date is not None:
            rows = source._bounded_rows(rows, as_of_date=as_of_date, window_days=365)[:10]
        trace: dict[str, object] = {
            "source_id": "em_data",
            "status": "available" if rows else "no_data",
            "count": len(rows),
        }
    except RESPONSE_ERRORS as exc:
        record_runtime_failure("snapshots.reports" if kind == "reports" else "snapshots.catalysts", exc)
        rows = []
        trace = {
            "source_id": "em_data",
            "status": "provider_unavailable",
            "error_type": type(exc).__name__,
        }
    return rows, trace


def collect_reports(
    source: ResearchSources,
    adapter: type[AkShareCatalystAdapter],
    query: str,
    symbol: str,
    as_of_date: date | None,
) -> dict[str, object]:
    reports, trace = _catalyst_rows(source, adapter, symbol, as_of_date, "reports")
    attempts = [trace]
    if as_of_date is None:
        search = source._safe_search(query=f"{query} 研报 评级 目标价", dimension="research")
        browser = source._safe_browser(source_ids=("stockstar",), symbol=symbol, query=query)
        results = _parse_results(search)
        evidence = _parse_sources(browser, "evidence")
        attempts.extend(_parse_trace(search))
        attempts.extend(_parse_trace(browser))
    else:
        results, evidence = [], {}
    available = bool(reports or results or evidence)
    return {
        "reports": reports,
        "web_research": results,
        "browser_evidence": evidence,
        "availability": "available" if available else "data_gap",
        "data_gap": [] if available else ["research_reports_missing"],
        "_source": {"vendor": "akshare", "provider_id": "akshare_research", "source_id": "em_data"},
        "_source_trace": attempts,
    }


def collect_macro(
    source: ResearchSources,
    adapter: type[AkShareSectorAdapter],
    query: str,
    symbol: str,
    as_of_date: date | None,
) -> dict[str, object]:
    client = adapter()
    query_end = as_of_date or date.today()
    query_start = query_end - timedelta(days=30)
    query_window = {"start": query_start.isoformat(), "end": query_end.isoformat()}
    attempt: dict[str, object] = {
        "source_id": "em_push2",
        "interface": "akshare.index_zh_a_hist",
        "symbol": "000300",
        "request_executed": True,
        "query_window": query_window,
    }
    try:
        benchmark = client.get_benchmark_snapshot(
            start_date=query_start.strftime("%Y%m%d"), end_date=query_end.strftime("%Y%m%d")
        )
        trace = {**attempt, "status": "available" if benchmark else "no_data"}
    except RESPONSE_ERRORS as exc:
        record_runtime_failure("snapshots.benchmark", exc)
        benchmark = {}
        trace = {**attempt, "status": "provider_unavailable", **describe_disclosure_error(exc)}
    attempts = [trace]
    if as_of_date is None:
        search = source._safe_search(query=f"{query} 利率 汇率 宏观 政策 大宗商品", dimension="macro")
        news = source._safe_news(symbol=symbol, name=query)
        results = _parse_results(search)
        sources = _parse_sources(news, "sources")
        attempts.extend(_parse_trace(search))
        attempts.extend(_parse_trace(news))
    else:
        results, sources = [], {}
    available = bool(benchmark or results or sources)
    return {
        "benchmark": benchmark,
        "query_window": query_window,
        "web_search": results,
        "news_multi_source": sources,
        "availability": "available" if available else "data_gap",
        "data_gap": [] if available else ["macro_evidence_missing"],
        "_source": {
            "vendor": "uzi_macro",
            "provider_id": "uzi_macro_multi",
            "source_id": "ddgs" if results else "em_push2",
        },
        "_source_trace": attempts,
    }


def collect_risk_news(
    source: ResearchSources,
    adapter: type[AkShareCatalystAdapter],
    query: str,
    symbol: str,
    as_of_date: date | None,
) -> dict[str, object]:
    articles, trace = _catalyst_rows(source, adapter, symbol, as_of_date, "news")
    if as_of_date is None:
        direct = source._safe_news(symbol=symbol, name=query)
    search = source._historical_safe_search(
        query=f"{query} 风险 骗局 荐股 庄家 股吧", dimension="trap", historical=as_of_date is not None
    )
    hot = (
        source._safe_hottrend(name=query, symbol=symbol)
        if as_of_date is None
        else {"mentions": {}, "total_hits": 0, "source_trace": []}
    )
    sources = _parse_sources(direct, "sources") if as_of_date is None else {}
    results = _parse_results(search)
    available = bool(articles or sources or results or hot.get("total_hits"))
    return {
        "news": articles,
        "news_multi_source": sources,
        "web_search": results,
        "hot_trend_mentions": hot,
        "availability": "available" if available else "data_gap",
        "data_gap": [] if available else ["trap_news_missing"],
        "_source": {
            "vendor": "uzi_trap",
            "provider_id": "uzi_trap_multi",
            "source_id": "ddgs" if results else "em_data",
        },
        "_source_trace": [
            trace,
            *(_parse_trace(direct) if as_of_date is None else ()),
            *_parse_trace(search),
            *_parse_trace(hot),
        ],
    }
