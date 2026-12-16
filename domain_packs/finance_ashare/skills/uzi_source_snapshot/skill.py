from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, Protocol, cast

import akshare as ak
from pandas import DataFrame

from domain_packs.finance_ashare.skills.fundamental_snapshot.skill import (
    FundamentalSnapshotSkill,
)
from domain_packs.finance_ashare.skills.market_snapshot.skill import MarketSnapshotSkill
from domain_packs.finance_ashare.skills.uzi_source_snapshot.materials import (
    collect_futures,
    collect_materials,
    read_contracts,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.peers import (
    collect_peers,
    collect_similar,
    enrich_local_peers,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.profiles import (
    SnapshotQuery,
    collect_chain,
    collect_governance,
    collect_governance_tables,
    collect_valuation,
    domestic_profile,
    foreign_profile,
    historical_industry,
    parse_context_trace,
    parse_fields,
    project_industry,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.research import (
    collect_macro,
    collect_reports,
    collect_risk_news,
    parse_results,
    parse_sources,
    parse_trace,
)
from research_system.adapters.akshare.catalyst import (
    AkShareCatalystAdapter,
)
from research_system.adapters.akshare.pit_context import (
    AkSharePitContextAdapter,
)
from research_system.adapters.akshare.queries import (
    call_with_retry,
    table_error_type,
    table_failure,
)
from research_system.adapters.akshare.sector import AkShareSectorAdapter
from research_system.adapters.vendors import akshare_utils
from research_system.adapters.vendors.akshare_utils import (
    coerce_numeric,
    normalize_value,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_execution import RESPONSE_ERRORS
from research_system.adapters.vendors.provider_registry import (
    ProviderSpec,
    VendorProviderRegistry,
)
from research_system.adapters.vendors.uzi_browser_adapter import UziBrowserAdapter
from research_system.adapters.vendors.uzi_contest_adapter import UziContestAdapter
from research_system.adapters.vendors.uzi_global_peer_adapter import (
    fetch_global_peer_comparison,
    global_peers_enabled,
)
from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.adapters.vendors.yfinance_fundamental_adapter import (
    YFinanceFundamentalAdapter,
)
from research_system.common.timeutil import parse_date_object
from research_system.configuration import Settings
from research_system.contracts.providers import ProviderError
from research_system.market_data.instruments import SecurityIdentityResolver
from research_system.runtime.event_store import record_runtime_failure
from research_system.schemas.snapshots import (
    SnapshotSource,
    SnapshotType,
    VerifiedSnapshot,
)

_MANAGED_DIMENSIONS = frozenset({"industry", "materials", "futures", "valuation", "governance"})


def _pop_trace(facts: dict[str, object]) -> list[dict[str, object]]:
    rows = facts.pop("_source_trace", None)
    return list(cast(list[dict[str, object]], rows)) if rows else []


class _PreferredDimension(Protocol):
    def __call__(
        self,
        dimension: str,
        ticker: str,
        fallback: Callable[[], dict[str, object]],
        *,
        settings: Settings | None,
        dependencies: dict[str, dict[str, object]],
        as_of_date: date | None,
    ) -> dict[str, object]: ...


UZI_INDUSTRY_MATERIALS: dict[str, tuple[tuple[str, str], ...]] = {
    "光学光电子": (("玻璃", "FG0"), ("铜", "CU0")),
    "半导体": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "半导体设备": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "半导体材料": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "集成电路制造": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "数字芯片设计": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "模拟芯片设计": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "集成电路封测": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "分立器件": (("铜", "CU0"), ("黄金", "AU0"), ("白银", "AG0")),
    "医药生物": (("黄金", "AU0"),),
    "电池": (("碳酸锂", "LC0"), ("镍", "NI0"), ("钴", "")),
    "钢铁": (("铁矿石", "I0"), ("焦炭", "J0"), ("螺纹钢", "RB0")),
    "建材": (("水泥", ""), ("玻璃", "FG0"), ("沥青", "BU0")),
    "化工": (("原油", "SC0"), ("聚丙烯", "PP0"), ("PVC", "V0"), ("甲醇", "MA0")),
    "白酒": (("玉米", "C0"), ("大豆", "A0")),
    "养殖业": (("豆粕", "M0"), ("玉米", "C0"), ("生猪", "LH0")),
    "农业": (("大豆", "A0"), ("玉米", "C0"), ("棕榈油", "P0")),
    "工业金属": (("沪铝", "AL0"), ("沪铜", "CU0"), ("沪锌", "ZN0")),
    "有色金属": (("沪铝", "AL0"), ("沪铜", "CU0"), ("沪镍", "NI0")),
    "贵金属": (("黄金", "AU0"), ("白银", "AG0")),
    "能源金属": (("碳酸锂", "LC0"), ("镍", "NI0")),
    "小金属": (("沪锡", "SN0"), ("沪铅", "PB0")),
    "煤炭开采": (("焦煤", "JM0"), ("动力煤", "ZC0")),
    "煤炭": (("焦煤", "JM0"), ("动力煤", "ZC0")),
    "焦炭": (("焦炭", "J0"), ("焦煤", "JM0")),
    "油气开采": (("原油", "SC0"),),
}


class UziSourceSnapshotSkill:
    """Finance Pack source adapter for UZI's non-core dimensions.

    Each dimension is still an independent Snapshot Artifact. Unsupported
    sources return an explicit degraded record so the Planner and UI can show
    the gap instead of silently pretending that the dimension was collected.
    """

    skill_name = "uzi_source_snapshot_skill"
    snapshot_type = ""
    _SECTOR_ALIASES = (
        (("酒", "饮料"), "酿酒行业"),
        (("银行",), "银行"),
        (("证券", "资本市场服务"), "证券"),
        (("保险",), "保险"),
        (("房地产",), "房地产开发"),
        (("半导体",), "半导体"),
        (("电力",), "电力行业"),
        (("煤炭",), "煤炭行业"),
        (("钢铁", "黑色金属冶炼"), "钢铁行业"),
    )

    def __init__(self, provider_registry: VendorProviderRegistry | None = None) -> None:
        self.provider_registry = provider_registry

    def run(
        self,
        *,
        query: str,
        symbol: str | None = None,
        dependencies: dict[str, dict[str, Any]] | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
    ) -> dict[str, Any]:
        del cutoff_at
        snapshot_date = (as_of_date or date.today()).isoformat()
        provider = self._selected_provider()
        try:
            facts = self._collect_with_priority(
                query=query,
                symbol=symbol,
                dependencies=dependencies if dependencies is not None else {},
                as_of_date=as_of_date,
            )
            source_meta = parse_fields(facts.pop("_source", None))
            source_trace = _pop_trace(facts)
            source = _parse_source(self, provider, source_meta)
            availability = str(facts.get("availability") or "").lower()
            if not facts or availability in {"data_gap", "degraded"}:
                return self._degraded(
                    query=query,
                    symbol=symbol,
                    snapshot_date=snapshot_date,
                    source=source,
                    reason=str(facts.get("degrade_reason") or "source_data_gap"),
                    facts=facts,
                    source_trace=source_trace,
                )
            return VerifiedSnapshot(
                snapshot_type=cast(SnapshotType, self.snapshot_type),
                symbol=symbol,
                query=query,
                snapshot_date=snapshot_date,
                facts=facts,
                source=source,
                primary_source=source,
                source_confidence="medium",
                source_trace=source_trace,
                field_sources=cast(
                    dict[str, str | dict[str, object]], parse_fields(facts.pop("_field_sources", None))
                ),
            ).model_dump(mode="json")
        except Exception as exc:  # noqa: BLE001 - One snapshot task publishes its own failure state.
            record_runtime_failure("snapshots.task", exc)
            source = SnapshotSource(
                skill=self.skill_name,
                vendor=provider.vendor_name if provider is not None else "finance_pack",
                from_cache=False,
                provider_id=provider.provider_id
                if provider is not None
                else f"finance_pack.{self.snapshot_type or 'unknown'}",
                source_id=provider.source_id if provider is not None else "finance_pack",
                chain_position=0,
                dim=self.snapshot_type or "unknown",
            )
            return self._degraded(
                query=query,
                symbol=symbol,
                snapshot_date=snapshot_date,
                source=source,
                reason=f"provider_failure:{exc.__class__.__name__}",
                facts={
                    "availability": "data_gap",
                    "error_type": exc.__class__.__name__,
                },
                source_trace=[
                    {
                        "source_id": source.source_id,
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                ],
            )

    def _collect_with_priority(
        self,
        *,
        query: str,
        symbol: str | None,
        dependencies: dict[str, dict[str, object]],
        as_of_date: date | None,
    ) -> dict[str, object]:
        """Apply the same source policy to direct and historical Pack calls."""
        settings = self.provider_registry.settings if self.provider_registry else None
        if not symbol or (
            self.snapshot_type not in _MANAGED_DIMENSIONS
            and (settings is None or not (settings.tushare_proxy_token or settings.tushare_token))
        ):
            return self._collect(
                query=query, symbol=symbol, dependencies=dependencies, as_of_date=as_of_date
            )
        from domain_packs.finance_ashare.snapshot_facts import (
            UZI_FETCHER_BY_SNAPSHOT_TYPE,
            parse_historical_facts,
        )
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import (
            run_preferred_dimension,
        )

        original_facts: dict[str, object] = {}

        def fallback() -> dict[str, object]:
            original_facts.update(
                self._collect(
                    query=query,
                    symbol=symbol,
                    dependencies=dependencies,
                    as_of_date=as_of_date,
                )
            )
            source = _native_source(self, original_facts)
            return {
                "ticker": symbol,
                "data": parse_historical_facts(self.snapshot_type, original_facts),
                "source": source["provider_id"],
                "_source": source,
                "_source_trace": parse_context_trace(original_facts),
                "field_sources": parse_fields(original_facts.get("_field_sources")),
                # A partially populated lower-priority result can still fill
                # holes. Do not discard its valid fields just for being degraded.
                **(
                    {"error": "source_data_gap"}
                    if original_facts.get("availability")
                    in {"provider_unavailable", "parse_failed", "rate_limited", "no_data"}
                    else {}
                ),
            }

        preferred: _PreferredDimension = run_preferred_dimension
        result = preferred(
            UZI_FETCHER_BY_SNAPSHOT_TYPE.get(self.snapshot_type, self.snapshot_type),
            symbol,
            fallback,
            settings=settings,
            dependencies=dependencies,
            as_of_date=as_of_date,
        )
        return _project_priority(self.snapshot_type, original_facts, result)

    def _collect(
        self,
        *,
        query: str,
        symbol: str | None,
        dependencies: dict[str, dict[str, object]] | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, object]:
        if not symbol:
            return {"availability": "data_gap", "degrade_reason": "symbol_missing"}
        request = SnapshotQuery(
            query, symbol, dependencies if dependencies is not None else {}, as_of_date
        )
        if self.snapshot_type == "kline":
            return _collect_kline(self, request)
        if self.snapshot_type == "valuation":
            market_snapshot = MarketSnapshotSkill(provider_registry=self.provider_registry).run(
                query=query, symbol=symbol, as_of_date=as_of_date
            )
            return collect_valuation(self, request, market_snapshot, MarketRouter)
        if self.snapshot_type in {"governance", "peers", "moat"}:
            return _collect_fundamentals(self, request)
        if self.snapshot_type == "chain":
            return collect_chain(self, request, AkSharePitContextAdapter, AkShareSectorAdapter)
        if self.snapshot_type == "materials":
            return collect_materials(self, request)
        if self.snapshot_type == "futures":
            return collect_futures(self, request)
        if self.snapshot_type == "similar_stocks":
            return collect_similar(self, request, AkShareSectorAdapter)
        if self.snapshot_type == "fund_holders":
            return _collect_fund_holders(self, request)
        return _collect_context(self, request)

    def _selected_provider(self) -> ProviderSpec | None:
        if self.provider_registry is None or not self.snapshot_type:
            return None
        chain = self.provider_registry.get_provider_chain(self.snapshot_type, "cn_equity")
        return chain[0] if chain else None

    def _collect_contests(self, symbol: str) -> dict[str, object]:
        settings = self.provider_registry.settings if self.provider_registry is not None else None
        if settings is None:
            return {
                "availability": "data_gap",
                "data_gap": ["settings_missing"],
                "degrade_reason": "settings_missing",
            }
        facts = UziContestAdapter(settings).get_snapshot(symbol=symbol)
        trace = parse_trace(facts)
        facts.pop("source_trace", None)
        primary = next((row for row in trace if row.get("status") == "available"), None)
        facts["_source"] = {
            "vendor": "uzi_contests",
            "provider_id": "uzi_contests_multi",
            "source_id": str(
                primary["source_id"] if primary and primary.get("source_id") else "xueqiu_f10"
            ),
        }
        facts["_source_trace"] = trace
        return facts

    def _industry_context(
        self,
        symbol: str,
        *,
        query: str = "",
        as_of_date: date | None = None,
        dependencies: dict[str, dict[str, object]] | None = None,
    ) -> dict[str, object]:
        route = MarketRouter().classify(symbol=symbol, query=query)
        if as_of_date is not None:
            return historical_industry(self, AkSharePitContextAdapter, symbol, as_of_date, dependencies)
        trace: list[dict[str, object]] = []
        domestic = route.market == "cn_equity"
        if domestic:
            info = domestic_profile(
                lambda: call_with_retry(
                    lambda: ak.stock_individual_info_em(symbol=symbol), retries=3, delay_seconds=1.0
                ),
                lambda: call_with_retry(
                    lambda: ak.stock_profile_cninfo(symbol=symbol), retries=3, delay_seconds=1.0
                ),
                trace,
            )
        else:
            info = foreign_profile(symbol, YFinanceFundamentalAdapter, trace)
        return project_industry(self, symbol, query, domestic, info, trace, AkShareSectorAdapter)

    @classmethod
    def _known_sector(cls, industry: str) -> dict[str, object]:
        normalized = str(industry or "").strip()
        for keywords, sector_name in cls._SECTOR_ALIASES:
            if any(keyword in normalized for keyword in keywords):
                return {
                    "sector_name": sector_name,
                    "sector_type": "industry",
                    "catalog_source": "deterministic_industry_alias",
                    "matched_query": normalized,
                    "exact": normalized == sector_name,
                }
        return {}

    @classmethod
    def _structured_governance(cls, symbol: str, *, as_of_date: date | None = None) -> dict[str, object]:
        code = "".join(character for character in str(symbol or "") if character.isdigit())[-6:]

        def pledge_table() -> DataFrame:
            return ak.stock_gpzy_pledge_ratio_em()

        endpoints = (
            (
                "em_data.stock_gpzy_pledge_ratio",
                pledge_table,
                "company_pledge_statistics",
            ),
            (
                "em_data.stock_ggcg",
                lambda: ak.stock_ggcg_em(symbol="近一年"),
                "insider_trades_1y",
            ),
        )
        return collect_governance_tables(
            code,
            as_of_date,
            endpoints,
            lambda loader: call_with_retry(loader, retries=1, delay_seconds=0.2),
            cls._bounded_rows,
        )

    def _safe_search(self, *, query: str, dimension: str) -> dict[str, object]:
        try:
            payload = UziWebSearchAdapter().search(query=query, dimension=dimension, max_results=8)
            return {
                **payload,
                "source_trace": list(
                    payload.get("source_trace")
                    or [
                        {
                            "source_id": "ddgs",
                            "status": "available",
                            "count": payload.get("result_count", 0),
                        }
                    ]
                ),
            }
        except Exception as exc:  # noqa: BLE001 - An optional external web search has a separate source trace.
            record_runtime_failure("snapshots.search", exc)
            return {
                "results": [],
                "source_trace": [
                    {
                        "source_id": "ddgs",
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                ],
            }

    def _historical_safe_search(
        self,
        *,
        query: str,
        dimension: str,
        historical: bool,
    ) -> dict[str, object]:
        if historical:
            return {
                "results": [],
                "source_trace": [
                    {
                        "source_id": "ddgs",
                        "status": "not_queried",
                        "reason_code": "unbounded_search_not_pit_safe",
                    }
                ],
            }
        return self._safe_search(query=query, dimension=dimension)

    @staticmethod
    def _safe_news(*, symbol: str, name: str) -> dict[str, object]:
        try:
            return UziNewsAdapter().get_news(symbol=symbol, name=name, limit=20)
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.news", exc)
            return {
                "sources": {},
                "source_trace": [
                    {
                        "source_id": "uzi_news_http",
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                ],
            }

    @staticmethod
    def _safe_hottrend(*, name: str, symbol: str) -> dict[str, object]:
        try:
            return UziHotTrendAdapter().get_mentions(name=name, extra_keywords=[symbol])
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.hottrend", exc)
            return {
                "mentions": {},
                "total_hits": 0,
                "source_trace": [
                    {
                        "source_id": "hottrend",
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                ],
            }

    def _safe_browser(
        self, *, source_ids: tuple[str, ...], symbol: str, query: str
    ) -> dict[str, object]:
        settings = self.provider_registry.settings if self.provider_registry is not None else None
        if settings is None:
            return {
                "evidence": {},
                "source_trace": [
                    {
                        "source_id": source_id,
                        "status": "disabled",
                        "reason": "settings_missing",
                    }
                    for source_id in source_ids
                ],
            }
        return UziBrowserAdapter(settings).collect_many(
            source_ids=source_ids, symbol=symbol, query=query
        )

    def _historical_safe_browser(
        self,
        *,
        source_ids: tuple[str, ...],
        symbol: str,
        query: str,
        historical: bool,
    ) -> dict[str, object]:
        if historical:
            return {
                "evidence": {},
                "source_trace": [
                    {
                        "source_id": source_id,
                        "status": "not_queried",
                        "reason_code": "current_page_not_pit_safe",
                    }
                    for source_id in source_ids
                ],
            }
        return self._safe_browser(source_ids=source_ids, symbol=symbol, query=query)

    @staticmethod
    def _from_snapshot(snapshot: dict[str, object], facts: dict[str, object]) -> dict[str, object]:
        source = parse_fields(snapshot.get("source"))
        explicit_trace = _pop_trace(facts)
        facts["_source"] = {
            "vendor": source.get("vendor") or "finance_pack",
            "provider_id": source.get("provider_id") or "finance_pack",
            "source_id": source.get("source_id") or "finance_pack",
            "chain_position": source.get("chain_position") or 0,
        }
        facts["_source_trace"] = explicit_trace or parse_trace(snapshot)
        return facts

    @staticmethod
    def _cninfo_market_weighted_pe(
        *, as_of_date: date | None = None
    ) -> tuple[float | None, str | None, str | None]:
        def fetch_day(day: date) -> DataFrame:
            return call_with_retry(
                lambda: ak.stock_industry_pe_ratio_cninfo(
                    symbol="证监会行业分类", date=day.strftime("%Y%m%d")
                ),
                retries=1,
                delay_seconds=0.2,
            )

        for offset in range(1, 8):
            snapshot_date = (as_of_date or date.today()) - timedelta(days=offset)
            try:
                frame = fetch_day(snapshot_date)
            except ProviderError as exc:
                record_runtime_failure("snapshots.industry_pe", exc)
                continue
            # Third-party tables may have no usable frame for this date.
            if frame is None or getattr(frame, "empty", True):
                continue
            if as_of_date is not None:
                date_column = next(
                    (
                        column
                        for column in ("date", "日期", "交易日期", "trade_date")
                        if column in frame.columns
                    ),
                    None,
                )
                if date_column is None:
                    continue
                parsed = frame[date_column].map(UziSourceSnapshotSkill._calendar_date)
                frame = frame[parsed.map(lambda value: value is not None and value <= as_of_date)]
                if frame.empty:
                    continue
            pe_column = next(
                (
                    str(column)
                    for column in frame.columns
                    if "市盈率" in str(column) and "加权" in str(column)
                ),
                None,
            )
            if not pe_column:
                continue
            values = [
                number
                for number in (coerce_numeric(value) for value in frame[pe_column].tolist())
                if number is not None and 0 < float(number) < 500
            ]
            if values:
                return (
                    round(sum(float(value) for value in values) / len(values), 2),
                    snapshot_date.isoformat(),
                    pe_column,
                )
        return None, None, None

    @staticmethod
    def _material_contracts(industry: str) -> tuple[tuple[str, str], ...]:
        industry = str(industry or "").strip()
        if not industry:
            return ()
        if industry in UZI_INDUSTRY_MATERIALS:
            return tuple(row for row in UZI_INDUSTRY_MATERIALS[industry] if row[1])
        for key, rows in UZI_INDUSTRY_MATERIALS.items():
            if key[:2] in industry or industry[:2] in key:
                return tuple(row for row in rows if row[1])
        return ()

    @staticmethod
    def _price_query_window(as_of_date: date, window_days: int) -> dict[str, str]:
        return {
            "start": (as_of_date - timedelta(days=window_days)).isoformat(),
            "end": as_of_date.isoformat(),
        }

    @classmethod
    def _historical_material_row_safe(cls, row: dict[str, object], *, as_of_date: date) -> bool:
        """Old safe=True labels alone cannot authorize historical linkage.

        Earlier snapshots lacked price dates and could contain next-day closes
        or an empty-industry fallback. Require the new point-by-point evidence
        before reusing their contract mapping in a historical futures request.
        """
        prices = row.get("price_history_12m")
        raw_dates = row.get("price_history_dates_12m")
        if (
            not isinstance(prices, list)
            or not prices
            or not isinstance(raw_dates, list)
        ):
            return False
        if len(prices) != len(raw_dates):
            return False
        dates = [cls._calendar_date(value) for value in raw_dates]
        if not all(
            value is not None and as_of_date - timedelta(days=550) <= value <= as_of_date
            for value in dates
        ):
            return False
        if (
            dates != sorted(cast(list[date], dates))
            or cls._calendar_date(row.get("latest_record_date")) != dates[-1]
        ):
            return False
        latest = cast(dict[str, object], row.get("latest_record") or {})
        return all(
            cls._calendar_date(latest[key]) == dates[-1]
            for key in ("日期", "date", "trade_date", "交易日期", "datetime")
            if key in latest
        )

    @classmethod
    def _futures_rows(
        cls,
        contracts: tuple[tuple[str, str], ...],
        *,
        as_of_date: date | None = None,
        window_days: int = 550,
        diagnostics: list[dict[str, object]] | None = None,
    ) -> list[dict[str, object]]:
        trace = diagnostics if diagnostics is not None else []
        window = cls._price_query_window(as_of_date, window_days) if as_of_date else None
        if not contracts:
            trace.append(
                {
                    "source_id": "akshare",
                    "query_scope": "futures_prices",
                    "status": "not_queried",
                    "request_executed": False,
                    "reason_code": "industry_material_mapping_missing",
                    **({"query_window": window} if window else {}),
                }
            )
            return []
        # Supported AKShare versions expose one of two Sina price endpoints.
        fetcher = getattr(ak, "futures_main_sina", None) or getattr(ak, "futures_zh_daily_sina", None)
        if not callable(fetcher):
            trace.append(
                {
                    "source_id": "akshare",
                    "query_scope": "futures_prices",
                    "status": "not_configured",
                    "request_executed": False,
                    "reason_code": "futures_interface_unavailable",
                    **({"query_window": window} if window else {}),
                }
            )
            return []
        price_table = cast(Callable[..., DataFrame | None], fetcher)

        def fetch(contract: str) -> DataFrame | None:
            return akshare_utils.call_with_retry(
                lambda: price_table(symbol=contract), retries=1, delay_seconds=0.2
            )

        return read_contracts(
            contracts, trace, window, as_of_date, window_days, fetcher, fetch, cls._calendar_date
        )

    @classmethod
    def _bounded_rows(
        cls,
        rows: list[dict[str, object]],
        *,
        as_of_date: date,
        window_days: int,
    ) -> list[dict[str, object]]:
        start = as_of_date - timedelta(days=window_days)
        bounded: list[tuple[date, dict[str, object]]] = []
        for row in rows:
            record_date = next(
                (
                    parsed
                    for key in (
                        "published_at",
                        "publish_time",
                        "date",
                        "trade_date",
                        "report_date",
                        "period",
                        "公告日期",
                        "发布日期",
                        "报告期",
                        "持仓截止日期",
                        "交易日",
                        "变动日期",
                        "质押日期",
                        "统计日期",
                    )
                    if row.get(key) not in (None, "")
                    and (parsed := cls._calendar_date(row.get(key))) is not None
                ),
                None,
            )
            if record_date is not None and start <= record_date <= as_of_date:
                bounded.append((record_date, row))
        bounded.sort(key=lambda item: item[0], reverse=True)
        return [row for _record_date, row in bounded]

    @staticmethod
    def _calendar_date(value: object) -> date | None:
        day = parse_date_object(value)
        if day is not None:
            return day
        text = str(value or "").strip().replace("/", "-")
        for fmt, width in (
            ("%Y-%m-%d", 10),
            ("%Y%m%d", 8),
            ("%Y-%m", 7),
            ("%Y", 4),
        ):
            try:
                return datetime.strptime(text[:width], fmt).date()
            except ValueError as exc:
                # Historical archives include full dates, month labels and bare years.
                if fmt == "%Y" and text:
                    record_runtime_failure("snapshots.calendar_date", exc)
        return None

    @staticmethod
    def _enrich_local_peer_roe(
        *,
        target_symbol: str,
        peers: list[dict[str, object]],
    ) -> tuple[list[dict[str, object]], dict[str, object], list[dict[str, object]]]:
        def fetch(symbol: str) -> DataFrame | None:
            return call_with_retry(
                lambda: ak.stock_financial_analysis_indicator_em(symbol=symbol),
                retries=1,
                delay_seconds=0.2,
            )

        return enrich_local_peers(target_symbol, peers, fetch)

    def _degraded(
        self,
        *,
        query: str,
        symbol: str | None,
        snapshot_date: str,
        source: SnapshotSource,
        reason: str,
        facts: dict[str, object],
        source_trace: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        return VerifiedSnapshot(
            snapshot_type=cast(SnapshotType, self.snapshot_type),
            symbol=symbol,
            query=query,
            snapshot_date=snapshot_date,
            facts={"availability": "data_gap", **facts},
            source=source,
            primary_source=source,
            missing_fields=[self.snapshot_type],
            source_confidence="low",
            source_trace=source_trace if source_trace is not None else [],
            degraded=True,
            degrade_reason=reason,
        ).model_dump(mode="json")


def _parse_source(
    self: UziSourceSnapshotSkill, provider: ProviderSpec | None, source_meta: dict[str, object]
) -> SnapshotSource:
    return SnapshotSource(
        skill=self.skill_name,
        vendor=str(
            source_meta.get("vendor")
            or (provider.vendor_name if provider is not None else "finance_pack")
        ),
        from_cache=False,
        provider_id=str(
            source_meta.get("provider_id")
            or (
                provider.provider_id
                if provider is not None
                else f"finance_pack.{self.snapshot_type or 'unknown'}"
            )
        ),
        source_id=str(
            source_meta.get("source_id")
            or (provider.source_id if provider is not None else "finance_pack")
        ),
        chain_position=int(cast(int | str, source_meta.get("chain_position") or 0)),
        dim=self.snapshot_type or "unknown",
    )


def _project_priority(
    snapshot_type: str, original: dict[str, object], result: dict[str, object]
) -> dict[str, object]:
    source = parse_fields(result.get("_source"))
    wave_timing = result.get("_wave_timing")
    timing = {"_wave_timing": wave_timing} if isinstance(wave_timing, dict) else {}
    preferred = source.get("source_id") in {"tushare", "tushare_proxy"}
    if not preferred:
        use_original = snapshot_type not in _MANAGED_DIMENSIONS
        if snapshot_type == "materials":
            # A failed disclosure must not upgrade a missing material price.
            raw = cast(dict[str, object] | None, result.get("data"))
            use_original = not raw or not raw.get("cost_share_details")
        if use_original:
            return {
                **original,
                "_source": source,
                "_source_trace": parse_context_trace(result),
                **timing,
            }
    data = parse_fields(result.get("data"))
    availability: object = "available"
    if snapshot_type == "valuation" and result.get("_valuation_source_policy"):
        from research_system.adapters.tushare.observations import has_data
        from research_system.adapters.vendors.uzi_valuation_sources import FIELDS

        original.pop("valuation", None)
        availability = "available" if any(has_data(data.get(key)) for key in FIELDS) else "data_gap"
    elif snapshot_type == "futures":
        # Inventory metadata alone cannot prove a successful price request.
        original.pop("inventory", None)
        if not preferred:
            availability = original.get("availability", "data_gap")
    return {
        **original,
        **data,
        "availability": availability,
        "_uzi_raw_result": result,
        "_source": source,
        "_source_trace": parse_context_trace(result),
        "_field_sources": parse_fields(result.get("field_sources")),
        **timing,
    }


def _collect_context(self: UziSourceSnapshotSkill, request: SnapshotQuery) -> dict[str, object]:
    query, symbol, dependencies, as_of_date = request
    if self.snapshot_type == "contests" and as_of_date is not None:
        return {
            "availability": "data_gap",
            "data_gap": ["historical_contest_archive_unavailable"],
            "degrade_reason": "historical_contest_archive_unavailable",
            "_source": {
                "vendor": "uzi_contests",
                "provider_id": "uzi_contests_multi",
                "source_id": "contest_archive",
            },
            "_source_trace": [
                {
                    "source_id": "contest_archive",
                    "status": "not_configured",
                    "reason_code": "current_only",
                }
            ],
        }
    if self.snapshot_type == "research":
        return collect_reports(self, AkShareCatalystAdapter, query, symbol, as_of_date)
    if self.snapshot_type == "macro":
        return collect_macro(self, AkShareSectorAdapter, query, symbol, as_of_date)
    if self.snapshot_type == "industry":
        return self._industry_context(
            symbol, query=query, as_of_date=as_of_date, dependencies=dependencies
        )
    if self.snapshot_type == "trap":
        return collect_risk_news(self, AkShareCatalystAdapter, query, symbol, as_of_date)
    if self.snapshot_type == "contests":
        return self._collect_contests(symbol)
    return {
        "availability": "data_gap",
        "data_gap": [f"{self.snapshot_type}_provider_not_configured"],
        "degrade_reason": "provider_not_configured",
    }


def _collect_kline(self: UziSourceSnapshotSkill, request: SnapshotQuery) -> dict[str, object]:
    query, symbol, _, as_of_date = request
    snapshot = MarketSnapshotSkill(provider_registry=self.provider_registry).run(
        query=query,
        symbol=symbol,
        # True Weinstein Stage analysis compares MA200 with its value
        # 60 trading sessions ago.  365 calendar days often yield only
        # ~240 bars, so request enough history for the full rule input.
        history_days=550,
        as_of_date=as_of_date,
    )
    facts = parse_fields(snapshot.get("facts"))
    payload = parse_fields(facts.get("market_hist"))
    overview = parse_fields(facts.get("market_overview"))
    overview.pop("valuation_history", None)
    return self._from_snapshot(
        snapshot,
        {
            "history": payload,
            "market_overview": overview,
            "availability": "available" if payload else "data_gap",
            "data_gap": [] if payload else ["kline_missing"],
        },
    )


def _collect_fundamentals(self: UziSourceSnapshotSkill, request: SnapshotQuery) -> dict[str, object]:
    query, symbol, _, as_of_date = request
    fundamental = FundamentalSnapshotSkill(provider_registry=self.provider_registry).run(
        query=query, symbol=symbol, as_of_date=as_of_date
    )
    if self.snapshot_type == "governance":
        return collect_governance(self, request, fundamental)
    if self.snapshot_type == "peers":
        return collect_peers(
            self,
            request,
            fundamental,
            AkShareSectorAdapter,
            global_peers_enabled,
            fetch_global_peer_comparison,
        )
    facts = parse_fields(fundamental.get("facts"))
    moat_inputs: dict[str, object] = {
        "company_info": parse_fields(facts.get("info")),
        "financial_abstract": parse_fields(facts.get("financial_abstract")),
        "banking_metrics": parse_fields(facts.get("banking_metrics")),
    }
    search = self._historical_safe_search(
        query=f"{query} 竞争壁垒 市占率 品牌 定价权 专利",
        dimension="moat",
        historical=as_of_date is not None,
    )
    browser = self._historical_safe_browser(
        source_ids=("ths_f10",),
        symbol=symbol,
        query=query,
        historical=as_of_date is not None,
    )
    moat_inputs["web_search"] = parse_results(search)
    moat_inputs["browser_evidence"] = parse_sources(browser, "evidence")
    available = any(moat_inputs.values())
    return self._from_snapshot(
        fundamental,
        {
            **moat_inputs,
            "availability": "available" if available else "data_gap",
            "data_gap": [] if available else ["moat_inputs_missing"],
            "_source_trace": [
                *parse_trace(fundamental),
                *parse_trace(search),
                *parse_trace(browser),
            ],
        },
    )


def _native_source(self: UziSourceSnapshotSkill, original_facts: dict[str, object]) -> dict[str, object]:
    source = parse_fields(original_facts.get("_source"))
    if not source:
        providers = (
            self.provider_registry.get_provider_chain(self.snapshot_type, "cn_equity")
            if self.provider_registry
            else []
        )
        provider = next((p for p in providers if p.source_id not in {"tushare", "tushare_proxy"}), None)
        source = {
            "vendor": provider.vendor_name if provider else "finance_pack",
            "provider_id": provider.provider_id if provider else f"finance_pack.{self.snapshot_type}",
            "source_id": provider.source_id if provider else "finance_pack",
        }
    return source


def _missing_publication(source_meta: dict[str, str], count: int) -> dict[str, object]:
    return {
        "holders": [],
        "active_funds_count": None,
        "availability": "data_gap",
        "data_gap": ["fund_holders_publication_dates_missing"],
        "degrade_reason": "fund_holders_publication_dates_missing",
        "_source": source_meta,
        "_source_trace": [
            {
                "source_id": "sina",
                "status": "historical_version_unavailable",
                "reason_code": "fund_holders_publication_dates_missing",
                "source_row_count": count,
                "historical_result_count": None,
            }
        ],
    }


def _collect_fund_holders(self: UziSourceSnapshotSkill, request: SnapshotQuery) -> dict[str, object]:
    symbol, as_of_date = request.symbol, request.as_of_date
    source_meta = {"vendor": "akshare", "provider_id": "akshare_fund_holders", "source_id": "sina"}
    # Some AKShare releases omit the Sina holdings endpoint.
    fetcher = getattr(ak, "stock_fund_stock_holder", None)
    if not callable(fetcher):
        return {
            "availability": "data_gap",
            "data_gap": ["fund_holders_provider_missing"],
        }
    try:
        code = SecurityIdentityResolver().resolve_stock(symbol).code
        frame = call_with_retry(lambda: fetcher(symbol=code), retries=1, delay_seconds=0.2)
    except RESPONSE_ERRORS as exc:
        record_runtime_failure("snapshots.fund_holders", exc)
        return {
            "availability": "data_gap",
            "data_gap": ["fund_holders_provider_unavailable"],
            "degrade_reason": "fund_holders_provider_unavailable",
            "_source": source_meta,
            "_source_trace": [
                {
                    "source_id": "sina",
                    "status": "provider_unavailable",
                    "error_type": table_error_type(table_failure(exc)),
                }
            ],
        }
    rows = (
        [
            {str(key): normalize_value(value) for key, value in row.items()}
            for row in frame.to_dict("records")
        ]
        # Some SDKs return a placeholder when the external holdings table is missing.
        if frame is not None and not getattr(frame, "empty", True)
        else []
    )
    if as_of_date is not None:
        # Sina's 截止日期 is the portfolio's reporting period, not
        # when the public could see it. Do not certify the current
        # table as historical zero or backdate its holdings.
        publication_keys = ("published_at", "publish_time", "公告日期", "发布日期")
        if not rows or any(
            not any(self._calendar_date(row.get(key)) for key in publication_keys) for row in rows
        ):
            return _missing_publication(source_meta, len(rows))
        rows = self._bounded_rows(
            rows,
            as_of_date=as_of_date,
            window_days=5 * 366,
        )
    return {
        "holders": rows,
        "active_funds_count": len(rows),
        "availability": "available" if rows else "data_gap",
        "data_gap": [] if rows else ["fund_holders_missing"],
        "_source": source_meta,
        "_source_trace": [
            {
                "source_id": "sina",
                "status": "available" if rows else "no_data",
                "count": len(rows),
            }
        ],
    }


def _skill_type(snapshot_type: SnapshotType) -> type[UziSourceSnapshotSkill]:
    return type(
        f"{snapshot_type.title().replace('_', '')}SnapshotSkill",
        (UziSourceSnapshotSkill,),
        {
            "snapshot_type": snapshot_type,
            "skill_name": f"uzi_{snapshot_type}_snapshot_skill",
        },
    )


KlineSnapshotSkill = _skill_type("kline")
MacroSnapshotSkill = _skill_type("macro")
PeersSnapshotSkill = _skill_type("peers")
ResearchSnapshotSkill = _skill_type("research")
IndustrySnapshotSkill = _skill_type("industry")
MaterialsSnapshotSkill = _skill_type("materials")
FuturesSnapshotSkill = _skill_type("futures")
ValuationSnapshotSkill = _skill_type("valuation")
GovernanceSnapshotSkill = _skill_type("governance")
MoatSnapshotSkill = _skill_type("moat")
TrapSnapshotSkill = _skill_type("trap")
ContestsSnapshotSkill = _skill_type("contests")
ChainSnapshotSkill = _skill_type("chain")
FundHoldersSnapshotSkill = _skill_type("fund_holders")
SimilarStocksSnapshotSkill = _skill_type("similar_stocks")


__all__ = [
    "UziSourceSnapshotSkill",
    "KlineSnapshotSkill",
    "MacroSnapshotSkill",
    "PeersSnapshotSkill",
    "ResearchSnapshotSkill",
    "IndustrySnapshotSkill",
    "MaterialsSnapshotSkill",
    "FuturesSnapshotSkill",
    "ValuationSnapshotSkill",
    "GovernanceSnapshotSkill",
    "MoatSnapshotSkill",
    "TrapSnapshotSkill",
    "ContestsSnapshotSkill",
    "ChainSnapshotSkill",
    "FundHoldersSnapshotSkill",
    "SimilarStocksSnapshotSkill",
    "UZI_INDUSTRY_MATERIALS",
]
