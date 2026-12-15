from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import math
import os
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from threading import Event, Lock
from time import monotonic, sleep
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import requests

from domain_packs.finance_ashare.skills.capital_flow_snapshot.skill import (
    CapitalFlowSnapshotSkill,
)
from domain_packs.finance_ashare.skills.events_snapshot.skill import EventsSnapshotSkill
from domain_packs.finance_ashare.skills.fundamental_snapshot.skill import (
    FundamentalSnapshotSkill,
)
from domain_packs.finance_ashare.skills.lhb_snapshot.skill import LHBSnapshotSkill
from domain_packs.finance_ashare.skills.market_snapshot.skill import MarketSnapshotSkill
from domain_packs.finance_ashare.skills.notice_snapshot.skill import NoticeSnapshotSkill
from domain_packs.finance_ashare.skills.policy_snapshot.skill import PolicySnapshotSkill
from domain_packs.finance_ashare.skills.sector_snapshot.skill import SectorSnapshotSkill
from domain_packs.finance_ashare.skills.sentiment_snapshot.skill import (
    SentimentSnapshotSkill,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import (
    ChainSnapshotSkill,
    ContestsSnapshotSkill,
    FundHoldersSnapshotSkill,
    FuturesSnapshotSkill,
    GovernanceSnapshotSkill,
    IndustrySnapshotSkill,
    KlineSnapshotSkill,
    MacroSnapshotSkill,
    MaterialsSnapshotSkill,
    MoatSnapshotSkill,
    PeersSnapshotSkill,
    ResearchSnapshotSkill,
    SimilarStocksSnapshotSkill,
    TrapSnapshotSkill,
    ValuationSnapshotSkill,
)
from domain_packs.finance_ashare.tools.security_master import AShareSecurityMaster
from domain_packs.finance_ashare.tools.uzi_data_recovery import (
    assess_integrity,
    collect_qualitative_agent_evidence,
    recover_playwright_snapshots,
    recover_qualitative_snapshots,
    recover_suggested_fixes_until_exhausted,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import (
    UZI_ENVIRONMENT_LOCK,
    Uzi392FetcherRuntime,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.search_budget import (
    ThreadStockSearchBudget,
    submit_budget_context,
)
from research_system.adapters.vendors.akshare_utils import initialize_akshare_js_runtime
from research_system.adapters.vendors.baostock_socket_safety import (
    DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS,
    install_baostock_socket_safety,
)
from research_system.adapters.vendors.provider_execution import (
    classify_provider_exception,
    failure_facts,
)
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.tushare_client import TushareClientError
from research_system.adapters.vendors.uzi_request_timeout import (
    uzi_request_timeout_scope,
)
from research_system.runtime.platform.settings import Settings
from research_system.runtime.storage.jsonl import read_json, write_json


class _BasicMarketSnapshotSkill(MarketSnapshotSkill):
    """Retry transient 0_basic transport failures before price-only BaoStock."""

    @staticmethod
    def _market_loader(adapter, *args, **kwargs):
        load = MarketSnapshotSkill._market_loader(adapter, *args, **kwargs)
        # AkShare already retries its history request in the adapter.
        if adapter.vendor_name not in {"efinance", "tushare"}:
            return load

        def load_with_retry():
            for delay in (0.25, 0.5):
                try:
                    return load()
                except (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError):
                    pass
                except requests.HTTPError as exc:
                    if exc.response is None or exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                        raise
                except TushareClientError as exc:
                    if not str(exc).endswith(("transport failed", "rate limit")):
                        raise
                sleep(delay)
            return load()

        return load_with_retry


_SYMBOL_SKILLS = {
    "market": _BasicMarketSnapshotSkill,
    "fundamental": FundamentalSnapshotSkill,
    "notice": NoticeSnapshotSkill,
    "policy": PolicySnapshotSkill,
    "capital_flow": CapitalFlowSnapshotSkill,
    "sentiment": SentimentSnapshotSkill,
    "events": EventsSnapshotSkill,
    "lhb": LHBSnapshotSkill,
    "kline": KlineSnapshotSkill,
    "macro": MacroSnapshotSkill,
    "peers": PeersSnapshotSkill,
    "chain": ChainSnapshotSkill,
    "research": ResearchSnapshotSkill,
    "industry": IndustrySnapshotSkill,
    "materials": MaterialsSnapshotSkill,
    "futures": FuturesSnapshotSkill,
    "valuation": ValuationSnapshotSkill,
    "governance": GovernanceSnapshotSkill,
    "moat": MoatSnapshotSkill,
    "trap": TrapSnapshotSkill,
    "contests": ContestsSnapshotSkill,
    "fund_holders": FundHoldersSnapshotSkill,
    "similar_stocks": SimilarStocksSnapshotSkill,
}
_CANONICAL_SYMBOL_SKILLS = dict(_SYMBOL_SKILLS)
_UZI_FETCHER_BY_SNAPSHOT_TYPE = {
    "market": "0_basic",
    "fundamental": "1_financials",
    "kline": "2_kline",
    "macro": "3_macro",
    "peers": "4_peers",
    "chain": "5_chain",
    "research": "6_research",
    "industry": "7_industry",
    "materials": "8_materials",
    "futures": "9_futures",
    "valuation": "10_valuation",
    "governance": "11_governance",
    "capital_flow": "12_capital_flow",
    "policy": "13_policy",
    "moat": "14_moat",
    "events": "15_events",
    "lhb": "16_lhb",
    "sentiment": "17_sentiment",
    "trap": "18_trap",
    "contests": "19_contests",
    "fund_holders": "6_fund_holders",
    "similar_stocks": "similar_stocks",
}
_SCREEN_BASE_TYPES = ("market", "fundamental", "notice")
_SCREEN_ENRICHMENT_TYPES = ("capital_flow", "sentiment", "events", "lhb")
_SNAPSHOT_CACHE_TTLS = {
    "market": 3600,
    "capital_flow": 3600,
    "sentiment": 3600,
    "lhb": 3600,
    "kline": 3600,
    "fundamental": 86400,
    "notice": 86400,
    "events": 86400,
    "sector": 86400,
    "policy": 86400,
    "fund_holders": 90 * 86400,
    "similar_stocks": 86400,
}
_DEFAULT_SNAPSHOT_CACHE_TTL = 43200
_SNAPSHOT_CACHE_SCHEMA_VERSIONS = {
    "policy": "native-policy-topics-pit-v1+full-query-cache-v2",
    "governance": "controller-pledge-v2+chairman-disclosures-v2",
    "market": "valuation-history-v2",
    "fundamental": "financial-history-v3",
    "kline": "kline-550-v2",
    "peers": "global-peers-v2",
    "materials": "uzi-industry-materials-v2",
    "futures": "candidate-material-inventory-two-day-trend-v6",
    "capital_flow": "capital-main-flow-columns-v7",
}
_UZI_NATIVE_SNAPSHOT_CACHE_SCHEMA_VERSION = "uzi-3.9.4-native-raw-v1+quality-v3-native+tushare-priority-v3"
_UNAVAILABLE_QUALITY_STATUSES = {
    "degraded",
    "data_gap",
    "assumption_only",
    "no_data",
    "provider_unavailable",
    "rate_limited",
    "parse_failed",
}
_UZI_MINI_RACER_FETCHERS = frozenset({"7_industry", "10_valuation", "12_capital_flow"})
_UZI_MINI_RACER_LOCK = Lock()
_UZI_MINI_RACER_TIMEOUT_ACTIVE = Event()
_UZI_MAX_WORKERS = 6
_UZI_DEFAULT_SYMBOL_WORKERS = 5
_UZI_MAX_SYMBOL_WORKERS = 5
# Pinned UZI run_real_test.py uses one five-minute wave-2 ceiling and a
# separate three-minute bonus-wave ceiling for every profile.
_UZI_FETCHER_WAVE_TIMEOUT_SECONDS = 300.0
_UZI_BONUS_WAVE_TIMEOUT_SECONDS = 180.0
_UZI_DEFAULT_FETCHER_TIMEOUT_SECONDS = 90.0
from research_system.adapters.vendors.institutional_query_budget import CAPITAL_FLOW_COLLECTOR_BUDGET_SECONDS
from research_system.runtime.event_store import record_runtime_failure
_UZI_FETCHER_TIMEOUT_OVERRIDES = {
    # Four searches plus independent publisher-date checks after TuShare.
    "policy": 150.0,
    "capital_flow": CAPITAL_FLOW_COLLECTOR_BUDGET_SECONDS,
    "research": 180.0,
    "fundamental": 150.0,
    "valuation": 150.0,
    # Governance now reads a complete dated disclosure catalog and all relevant
    # PDFs after both TuShare endpoints, including long annual reports.
    "governance": 180.0,
    "events": 120.0,
}
_UZI_BONUS_FETCHER_TIMEOUT_SECONDS = 120.0
_UZI_SIMILAR_STOCKS_TOTAL_TIMEOUT_SECONDS = 60.0
_UZI_SIMILAR_STOCKS_HTTP_TIMEOUT_SECONDS = 5.0
_UZI_SERIAL_FETCHER_TIMEOUT_SECONDS = 45.0
_UZI_RECOVERY_TIMEOUT_SECONDS = 30.0
_UZI_INDIVIDUAL_DEADLINE_FETCHERS = frozenset({"11_governance", "16_lhb"})
_UZI_BONUS_SNAPSHOT_TYPES = frozenset({"fund_holders", "similar_stocks"})
_UZI_ROOT_ROUTE_INTENTS = frozenset(
    {
        "stock_check",
        "uzi_analyze_stock",
        "stock_compare",
        "uzi_portfolio_batch",
    }
)
_UZI_MULTI_ROOT_INTENTS = frozenset({"stock_compare", "uzi_portfolio_batch"})
_UZI_PROFILE_ENV_KEYS = (
    "UZI_DEPTH",
    "UZI_LITE",
    "UZI_DDG_BUDGET",
    "UZI_FUND_STATS_TOP",
)
_SNAPSHOT_PROVIDER_HINTS = {
    "market": "akshare",
    "fundamental": "akshare",
    "notice": "cninfo",
    "capital_flow": "akshare",
    "sentiment": "akshare",
    "events": "akshare",
    "lhb": "akshare",
    "sector": "akshare",
    "policy": "cninfo",
    "fund_holders": "akshare",
    "similar_stocks": "akshare",
}


def normalize_json_value(value: Any) -> Any:
    """Convert provider-native scalar values into strict JSON values.

    AkShare and pandas may expose ``date``, ``Timestamp`` or NumPy scalar
    objects inside otherwise ordinary dictionaries.  Pack artifacts and the
    raw-provider cache are JSON contracts, so those runtime-specific values
    must be normalized at the Pack boundary instead of relying on permissive
    ``default=str`` persistence.
    """

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, Enum):
        return normalize_json_value(value.value)
    if isinstance(value, (Path, UUID)):
        return str(value)
    if isinstance(value, dict):
        return {
            str(normalize_json_value(key)): normalize_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [normalize_json_value(item) for item in value]

    # NumPy scalar values expose ``item``; pandas Timestamp-like values expose
    # ``to_pydatetime``.  Keep these imports optional because providers are
    # allowed to run without pandas/NumPy in lightweight tests.
    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):
        converted = to_pydatetime()
        if converted is not value:
            return normalize_json_value(converted)
    scalar_item = getattr(value, "item", None)
    if callable(scalar_item):
        converted = scalar_item()
        if converted is not value:
            return normalize_json_value(converted)
    if str(value) in {"<NA>", "NaT", "nan"}:
        return None
    return value


def _uzi_fetcher_wave_timeout_seconds(profile: str | None) -> float:
    del profile
    return _UZI_FETCHER_WAVE_TIMEOUT_SECONDS


def _uzi_per_fetcher_timeout_seconds(snapshot_type: str) -> float:
    return _UZI_FETCHER_TIMEOUT_OVERRIDES.get(
        snapshot_type,
        _UZI_DEFAULT_FETCHER_TIMEOUT_SECONDS,
    )


@contextmanager
def _uzi_profile_environment(
    profile: str | None,
    provider_registry: VendorProviderRegistry | None,
):
    """Apply one pinned UZI profile for the complete concurrent fetch window.

    UZI 3.9.4 communicates the selected profile to fetchers through process
    environment variables.  A process-global lock is therefore the only safe
    way to retain native intra-run thread parallelism while preventing two
    Agent OS runs with different profiles from observing each other's values.
    """

    settings = (
        provider_registry.settings
        if provider_registry is not None
        else Settings.from_env(Path(__file__).resolve().parents[3])
    )
    # Initialize the pinned import boundary before importing ``lib`` modules.
    Uzi392FetcherRuntime(workspace_root=settings.workspace_root)
    profile_module = importlib.import_module("lib.analysis_profile")
    web_search_module = importlib.import_module("lib.web_search")
    selected = str(profile or "").strip().lower() or None
    with UZI_ENVIRONMENT_LOCK:
        native_profile = profile_module.get_profile(selected)
        # Spawned native fetchers inherit this request's source credentials.
        # The existing lock covers the complete worker lifetime and restores
        # values afterwards, so different Settings objects cannot cross-talk.
        source_env = {
            "TUSHARE_PROXY_TOKEN": getattr(settings, "tushare_proxy_token", None) or "",
            "TUSHARE_PROXY_URL": getattr(settings, "tushare_proxy_url", None) or "",
            "TUSHARE_TOKEN": getattr(settings, "tushare_token", None) or "",
            "TUSHARE_REQUEST_TIMEOUT_SECONDS": str(getattr(settings, "tushare_request_timeout_seconds", 15)),
        }
        previous = {key: os.environ.get(key) for key in (*_UZI_PROFILE_ENV_KEYS, *source_env)}
        try:
            os.environ.update(source_env)
            profile_module.apply_profile_to_env(native_profile)
            # A CLI invocation starts with a fresh module state.  Reset the
            # pinned DDG counter once per Agent OS collection so one report
            # cannot consume the next report's profile budget.
            budget_lock = getattr(web_search_module, "_BUDGET_LOCK")
            budget_state = getattr(web_search_module, "_BUDGET_STATE")
            with budget_lock:
                budget_state["used"] = 0
                budget_state["skipped"] = 0
            yield native_profile
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _fixed_basic_inputs(
    fixed_basic_by_symbol: Mapping[str, dict[str, Any]] | None,
    *,
    symbols: list[str],
    requested: tuple[str, ...],
    sector: str | None,
    uzi_root_route: bool,
    as_of_date: date | None,
    cutoff_at: datetime | None,
) -> dict[str, dict[str, Any]] | None:
    if fixed_basic_by_symbol is None:
        return None
    if uzi_root_route:
        raise ValueError("fixed_basic_root_route_forbidden")
    if (as_of_date is None) != (cutoff_at is None):
        raise ValueError("fixed_basic_historical_route_forbidden")
    if "market" in requested:
        raise ValueError("fixed_basic_market_request_conflict")
    if sector:
        raise ValueError("fixed_basic_sector_scope_forbidden")
    if not isinstance(fixed_basic_by_symbol, Mapping):
        raise ValueError("fixed_basic_mapping_invalid")  # noqa: TRY004 - static dependency validation contract
    if not symbols or set(fixed_basic_by_symbol) != set(symbols):
        raise ValueError("fixed_basic_symbol_scope_mismatch")
    fixed: dict[str, dict[str, Any]] = {}
    for symbol, raw in fixed_basic_by_symbol.items():
        if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), Mapping):
            raise ValueError("fixed_basic_dimresult_invalid")  # noqa: TRY004 - static dependency validation contract
        if as_of_date is not None:
            from research_system.market_data.fixed_pit_inputs import validate_pit_input
            validate_pit_input(raw, symbol=symbol, dimension="0_basic", day=as_of_date, cutoff=cutoff_at)
        fixed[symbol] = deepcopy({**raw, "data": dict(raw["data"])})
    return fixed


def _fixed_materials_inputs(value, basic, *, requested, symbols):
    if value is None:
        if basic is not None and "futures" in requested and "materials" not in requested:
            raise ValueError("fixed_materials_dependency_required")
        return None
    if basic is None:
        raise ValueError("fixed_materials_basic_required")
    if "materials" in requested:
        raise ValueError("fixed_materials_request_conflict")
    if "futures" not in requested:
        raise ValueError("fixed_materials_futures_required")
    if not isinstance(value, Mapping) or set(value) != set(symbols):
        raise ValueError("fixed_materials_symbol_scope_mismatch")
    for raw in value.values():
        if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), Mapping):
            raise ValueError("fixed_materials_dimresult_invalid")  # noqa: TRY004 - static dependency validation contract
    return deepcopy(dict(value))


def collect_snapshots(
    *,
    query: str,
    symbols: Iterable[str],
    snapshot_types: Iterable[str],
    sector: str | None = None,
    cancellation=None,
    cache_root: Path | None = None,
    research_profile: str | None = None,
    max_workers: int | None = None,
    provider_registry: VendorProviderRegistry | None = None,
    progress_callback=None,
    uzi_root_route: bool = False,
    uzi_root_route_mode: str = "single",
    no_resume: bool = False,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
    fixed_basic_by_symbol: Mapping[str, dict[str, Any]] | None = None,
    fixed_materials_by_symbol: Mapping[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect current/PIT snapshots, optionally rebuilding from caller-bound basic.

    Fixed inputs are explicitly scoped dependency transport. Historical inputs
    additionally require a matching snapshot/hash/date/cutoff binding.
    The caller owns DB/PIT/hash validation. They never enter the root/current
    basic fetch or unbound historical route, nor reuse/write an unbound host snapshot
    cache; native provider TTL and all fetch budgets remain unchanged.
    """
    requested = tuple(
        dict.fromkeys(str(item).strip() for item in snapshot_types if str(item).strip())
    )
    resolved_symbols = _unique_symbols(symbols)
    fixed_basic = _fixed_basic_inputs(
        fixed_basic_by_symbol, symbols=resolved_symbols, requested=requested,
        sector=sector, uzi_root_route=uzi_root_route, as_of_date=as_of_date,
        cutoff_at=cutoff_at,
    )
    fixed_materials = _fixed_materials_inputs(fixed_materials_by_symbol, fixed_basic,
                                             requested=requested, symbols=resolved_symbols)
    if fixed_materials is not None and as_of_date is not None:
        from research_system.market_data.fixed_pit_inputs import validate_pit_input
        for symbol, raw in fixed_materials.items():
            validate_pit_input(raw, symbol=symbol, dimension="8_materials", day=as_of_date, cutoff=cutoff_at)
    routed_types = [
        snapshot_type
        for snapshot_type in requested
        if _uses_uzi_fetcher(snapshot_type)
        and not (snapshot_type == "policy" and sector)
    ]
    has_uzi = any(_uses_uzi_fetcher(snapshot_type) for snapshot_type in requested)
    if has_uzi:
        with _uzi_profile_environment(research_profile, provider_registry):
            # The pinned UZI root router is a current-state workflow.  Historical
            # jobs must enter the source-bounded PIT path below; running the root
            # route and trimming its output afterwards can leak today's values.
            if uzi_root_route and routed_types and as_of_date is None:
                return _collect_snapshots_with_uzi_root_router(
                    query=query,
                    symbols=resolved_symbols,
                    snapshot_types=requested,
                    sector=sector,
                    cancellation=cancellation,
                    cache_root=cache_root,
                    research_profile=research_profile,
                    max_workers=max_workers,
                    provider_registry=provider_registry,
                    progress_callback=progress_callback,
                    route_mode=uzi_root_route_mode,
                    no_resume=no_resume,
                )
            # Preserve the established on-demand path: each explicit symbol
            # receives an independent native wave budget.
            if not sector and len(resolved_symbols) > 1:
                per_symbol_total = sum(
                    snapshot_type in _SYMBOL_SKILLS for snapshot_type in requested
                )
                aggregate_total = per_symbol_total * len(resolved_symbols)
                requested_symbol_workers = (
                    _UZI_DEFAULT_SYMBOL_WORKERS
                    if max_workers is None
                    else max(1, int(max_workers))
                )
                symbol_workers = min(
                    requested_symbol_workers,
                    _UZI_MAX_SYMBOL_WORKERS,
                    len(resolved_symbols),
                )
                progress_lock = Lock()
                completed_by_symbol: dict[int, int] = {}
                collected_by_symbol: dict[int, list[dict[str, Any]]] = {}

                def collect_symbol(
                    symbol_index: int,
                    symbol: str,
                ) -> list[dict[str, Any]]:
                    def emit_symbol_progress(progress: dict[str, Any]) -> None:
                        if not callable(progress_callback):
                            return
                        with progress_lock:
                            completed_by_symbol[symbol_index] = max(
                                completed_by_symbol.get(symbol_index, 0),
                                int(progress.get("completed") or 0),
                            )
                            progress_callback(
                                {
                                    **progress,
                                    "completed": sum(completed_by_symbol.values()),
                                    "total": aggregate_total,
                                }
                            )

                    return _collect_scoped_stock_snapshots(
                        query=query,
                        symbols=[symbol],
                        snapshot_types=requested,
                        sector=None,
                        cancellation=cancellation,
                        cache_root=cache_root,
                        research_profile=research_profile,
                        # ``max_workers`` controls concurrent stock
                        # pipelines.  UZI's inside-one-stock acquisition
                        # budget remains six, matching the current root
                        # workflow and avoiding the former accidental
                        # serialisation of fund holdings.
                        max_workers=_UZI_MAX_WORKERS,
                        provider_registry=provider_registry,
                        progress_callback=emit_symbol_progress,
                        as_of_date=as_of_date,
                        cutoff_at=cutoff_at,
                        fixed_basic_by_symbol=(
                            {symbol: fixed_basic[symbol]} if fixed_basic is not None else None
                        ),
                        fixed_materials_by_symbol=(
                            {symbol: fixed_materials[symbol]} if fixed_materials is not None else None
                        ),
                    )

                executor = ThreadPoolExecutor(
                    max_workers=symbol_workers,
                    thread_name_prefix="uzi-pit-symbol",
                )
                futures = {
                    executor.submit(collect_symbol, symbol_index, symbol): symbol_index
                    for symbol_index, symbol in enumerate(resolved_symbols)
                }
                try:
                    for future in as_completed(futures):
                        symbol_index = futures[future]
                        if _cancelled(cancellation):
                            for pending in futures:
                                pending.cancel()
                            break
                        collected_by_symbol[symbol_index] = future.result()
                finally:
                    # Historical PIT fetchers are governed by explicit
                    # per-dimension deadlines below.  A timed-out third-party
                    # HTTPS handshake cannot be killed by Python, so waiting
                    # here would turn the five-minute wave ceiling into an
                    # unbounded job.  Keep the native/current path's lifetime
                    # semantics unchanged while allowing historical jobs to
                    # settle their timeout snapshots immediately.
                    executor.shutdown(
                        wait=as_of_date is None,
                        cancel_futures=True,
                    )
                return [
                    row
                    for symbol_index in range(len(resolved_symbols))
                    for row in collected_by_symbol.get(symbol_index, [])
                ]
            return _collect_scoped_stock_snapshots(
                query=query,
                symbols=resolved_symbols,
                snapshot_types=requested,
                sector=sector,
                cancellation=cancellation,
                cache_root=cache_root,
                research_profile=research_profile,
                max_workers=max_workers,
                provider_registry=provider_registry,
                progress_callback=progress_callback,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
                fixed_basic_by_symbol=fixed_basic,
                fixed_materials_by_symbol=fixed_materials,
            )
    return _collect_snapshots(
        query=query,
        symbols=resolved_symbols,
        snapshot_types=requested,
        sector=sector,
        cancellation=cancellation,
        cache_root=cache_root,
        research_profile=research_profile,
        max_workers=max_workers,
        provider_registry=provider_registry,
        progress_callback=progress_callback,
        as_of_date=as_of_date,
        cutoff_at=cutoff_at,
        fixed_basic_by_symbol=fixed_basic,
        fixed_materials_by_symbol=fixed_materials,
    )


def _collect_scoped_stock_snapshots(**kwargs):
    """Keep scoped acquisition's native allowance independent of other stocks.

    Historical/sector entry semantics are unchanged. A timed-out current source
    retains its sealed private context; it cannot consume a later wave's quota.
    """
    if kwargs.get("as_of_date") is not None or kwargs.get("sector") or len(kwargs["symbols"]) != 1:
        return _collect_snapshots(**kwargs)
    profile = importlib.import_module("lib.analysis_profile").get_profile(kwargs.get("research_profile"))
    budget = ThreadStockSearchBudget(profile.ddg_budget)
    try:
        with budget.transport():
            rows = _collect_snapshots(**kwargs)
    finally:
        budget.seal()
    receipt = budget.receipt()
    return [{**row, "facts": {**(row.get("facts") or {}), "_uzi_execution": {
        "lane": "scoped_fetchers", "input_contract": "native-scoped-search-budget-v1",
        "search_budget": deepcopy(receipt),
    }}} for row in rows]


def _collect_snapshots_with_uzi_root_router(
    *,
    query: str,
    symbols: Iterable[str],
    snapshot_types: Iterable[str],
    sector: str | None,
    cancellation,
    cache_root: Path | None,
    research_profile: str | None,
    max_workers: int | None,
    provider_registry: VendorProviderRegistry | None,
    progress_callback,
    route_mode: str,
    no_resume: bool,
) -> list[dict[str, Any]]:
    """Collect each symbol through the pinned UZI root-default router once."""

    requested = list(
        dict.fromkeys(str(item).strip() for item in snapshot_types if str(item).strip())
    )
    providers = provider_registry or _default_provider_registry()
    resolved_symbols = _unique_symbols(symbols)
    snapshots: list[dict[str, Any]] = []
    sector_snapshot: dict[str, Any] | None = None

    if "sector" in requested and sector and not _cancelled(cancellation):
        sector_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="sector",
            target=sector,
            profile=research_profile,
        )
        if sector_snapshot is None:
            sector_snapshot = _instantiate_skill(SectorSnapshotSkill, providers).run(
                query=sector
            )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="sector",
                target=sector,
                profile=research_profile,
                snapshot=sector_snapshot,
            )
        snapshots.append(sector_snapshot)
        for symbol in _constituent_symbols(sector_snapshot):
            if symbol not in resolved_symbols:
                resolved_symbols.append(symbol)

    if "policy" in requested and sector and not _cancelled(cancellation):
        policy_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="policy",
            target=sector,
            profile=research_profile,
        )
        if policy_snapshot is None:
            # Sector policy research is an explicit Agent OS host capability,
            # not UZI's per-stock 13_policy dimension.  Keep the direct Pack
            # fallback identical to the governed Tool Registry path.
            policy_snapshot = _instantiate_skill(PolicySnapshotSkill, providers).run(
                query=query,
                sector=sector,
                constituents=_constituents(sector_snapshot),
            )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="policy",
                target=sector,
                profile=research_profile,
                snapshot=policy_snapshot,
            )
        snapshots.append(policy_snapshot)

    symbol_types = [
        item
        for item in requested
        if item in _SYMBOL_SKILLS and not (item == "policy" and sector)
    ]
    uzi_types = [item for item in symbol_types if _uses_uzi_fetcher(item)]
    total = len(resolved_symbols) * len(symbol_types)
    completed = 0
    requested_symbol_workers = (
        _UZI_DEFAULT_SYMBOL_WORKERS if max_workers is None else max(int(max_workers), 1)
    )
    symbol_workers = min(
        requested_symbol_workers,
        _UZI_MAX_SYMBOL_WORKERS,
        max(len(resolved_symbols), 1),
    )

    settings = providers.settings
    runtime = Uzi392FetcherRuntime(workspace_root=settings.workspace_root)
    install_baostock_socket_safety(
        timeout_seconds=getattr(
            settings,
            "baostock_socket_timeout_seconds",
            DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS,
        )
    )
    allowlist = {
        str(item).strip().lower() for item in settings.sensitive_source_allowlist
    }
    xueqiu_enabled = (
        settings.sensitive_sources_enabled
        and "xueqiu" in allowlist
        and bool(settings.xueqiu_cookie)
    )
    route_options = {
        "cognitrade_root_route_mode": route_mode,
        # The v3 pipeline runs fetchers in spawned processes.  Pass the bonus
        # budget to the host runtime so its existing hard process scheduler,
        # rather than a parent-only requests patch, enforces the deadline.
        "cognitrade_pipeline_fetcher_timeout_overrides": {
            "similar_stocks": _UZI_SIMILAR_STOCKS_TOTAL_TIMEOUT_SECONDS,
        },
        "cognitrade_xueqiu_policy": {
            "enabled": xueqiu_enabled,
            "cookie": settings.xueqiu_cookie if xueqiu_enabled else None,
        },
    }

    def emit(*, phase: str, snapshot_type: str) -> None:
        if callable(progress_callback):
            progress_callback(
                {
                    "phase": phase,
                    "snapshot_type": snapshot_type,
                    "completed": completed,
                    "total": total,
                }
            )

    def collect_symbol(symbol: str, scoped_route_options: dict[str, Any]):
        if _cancelled(cancellation):
            return None, None
        symbol_result: dict[str, Any] | None = None
        route_failure: Exception | None = None
        if uzi_types:
            try:
                with uzi_request_timeout_scope():
                    symbol_result = runtime.collect_symbol(
                        ticker=symbol,
                        max_workers=_UZI_MAX_WORKERS,
                        # UZI's dedicated versus/portfolio runners hard-code
                        # resume=True.  Request-local no_resume belongs only to
                        # the single-stock root CLI route.
                        resume=not no_resume if route_mode in {"single", "skill"} else True,
                        options=scoped_route_options,
                    )
                normalized = normalize_json_value(symbol_result)
                if not isinstance(normalized, dict):
                    raise TypeError("UZI symbol collection must normalize to an object")
                symbol_result = normalized
            except Exception as exc:  # noqa: BLE001 - Each native symbol has its own failure snapshot.
                record_runtime_failure("snapshots.symbol_route", exc)
                route_failure = exc
        return symbol_result, route_failure

    def project_symbol(
        symbol: str,
        symbol_result: dict[str, Any] | None,
        route_failure: Exception | None,
    ) -> list[dict[str, Any]]:
        symbol_snapshots: list[dict[str, Any]] = []
        for snapshot_type in symbol_types:
            if snapshot_type in uzi_types:
                if route_failure is not None or symbol_result is None:
                    snapshot = _fetcher_failure_snapshot(
                        query=query,
                        symbol=symbol,
                        snapshot_type=snapshot_type,
                        exc=route_failure
                        or RuntimeError("UZI symbol collection failed"),
                        symbol_route_failed=route_mode == "multi",
                    )
                else:
                    snapshot = _project_uzi_symbol_snapshot(
                        query=query,
                        requested_symbol=symbol,
                        snapshot_type=snapshot_type,
                        symbol_result=symbol_result,
                    )
            else:
                cached = _load_snapshot_cache(
                    cache_root=cache_root,
                    snapshot_type=snapshot_type,
                    target=symbol,
                    profile=research_profile,
                )
                if cached is not None:
                    snapshot = cached
                else:
                    snapshot = _run_snapshot_skill(
                        query,
                        symbol,
                        snapshot_type,
                        providers,
                        None,
                        research_profile,
                    )
                    _save_snapshot_cache(
                        cache_root=cache_root,
                        snapshot_type=snapshot_type,
                        target=symbol,
                        profile=research_profile,
                        snapshot=snapshot,
                    )
            symbol_snapshots.append(snapshot)
        return symbol_snapshots

    results_by_index: dict[int, list[dict[str, Any]]] = {}
    if resolved_symbols and not _cancelled(cancellation):
        # UZI's six workers remain the *inside-one-stock* fetcher budget.  The
        # request max_workers controls only how many complete symbol pipelines
        # may be in flight, capped at five to bound the worst case at thirty
        # provider child processes.  The runtime installs process-global UZI
        # wrappers once before these threads start, avoiding lock inversion and
        # preserving one profile/source policy for the whole request.
        with (
            runtime.parallel_symbol_collection_scope(
                options=route_options,
                cancellation=cancellation,
            ) as scoped_route_options,
            ThreadPoolExecutor(
                max_workers=symbol_workers,
                thread_name_prefix="uzi-symbol",
            ) as pool,
        ):
            next_index = 0
            in_flight = {}

            def submit_available() -> None:
                nonlocal next_index
                while (
                    not _cancelled(cancellation)
                    and next_index < len(resolved_symbols)
                    and len(in_flight) < symbol_workers
                ):
                    symbol_index = next_index
                    symbol = resolved_symbols[symbol_index]
                    emit(phase="collecting", snapshot_type=uzi_types[0])
                    future = pool.submit(
                        collect_symbol,
                        symbol,
                        scoped_route_options,
                    )
                    in_flight[future] = (symbol_index, symbol)
                    next_index += 1

            submit_available()
            while in_flight:
                done, _pending = wait(
                    in_flight,
                    timeout=0.1,
                    return_when=FIRST_COMPLETED,
                )
                if not done:
                    if _cancelled(cancellation):
                        for future in in_flight:
                            future.cancel()
                    continue

                for future in sorted(done, key=lambda item: in_flight[item][0]):
                    symbol_index, symbol = in_flight.pop(future)
                    if future.cancelled():
                        continue
                    symbol_result, route_failure = future.result()
                    if symbol_result is None and route_failure is None:
                        continue
                    rows = project_symbol(symbol, symbol_result, route_failure)
                    results_by_index[symbol_index] = rows
                    for row in rows:
                        completed += 1
                        emit(
                            phase="completed",
                            snapshot_type=str(row.get("snapshot_type") or ""),
                        )

                submit_available()

    for symbol_index in range(len(resolved_symbols)):
        snapshots.extend(results_by_index.get(symbol_index, []))

    if "sector" in requested and not sector:
        snapshots.append(_missing_scope_snapshot(query=query, snapshot_type="sector"))
    return snapshots


def _collect_snapshots(
    *,
    query: str,
    symbols: Iterable[str],
    snapshot_types: Iterable[str],
    sector: str | None = None,
    cancellation=None,
    cache_root: Path | None = None,
    research_profile: str | None = None,
    max_workers: int | None = None,
    provider_registry: VendorProviderRegistry | None = None,
    progress_callback=None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
    fixed_basic_by_symbol: Mapping[str, dict[str, Any]] | None = None,
    fixed_materials_by_symbol: Mapping[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect the Finance Pack's declared snapshots through shared vendor adapters."""
    requested = list(
        dict.fromkeys(str(item).strip() for item in snapshot_types if str(item).strip())
    )
    providers = provider_registry or _default_provider_registry()
    resolved_symbols = _unique_symbols(symbols)
    snapshots: list[dict[str, Any]] = []
    sector_snapshot: dict[str, Any] | None = None

    if "sector" in requested and sector and not _cancelled(cancellation):
        sector_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="sector",
            target=sector,
            profile=research_profile,
        )
        if sector_snapshot is None:
            sector_snapshot = _instantiate_skill(SectorSnapshotSkill, providers).run(
                query=sector
            )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="sector",
                target=sector,
                profile=research_profile,
                snapshot=sector_snapshot,
            )
        snapshots.append(sector_snapshot)
        for symbol in _constituent_symbols(sector_snapshot):
            if symbol not in resolved_symbols:
                resolved_symbols.append(symbol)

    if "policy" in requested and sector and not _cancelled(cancellation):
        policy_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="policy",
            target=sector,
            profile=research_profile,
        )
        if policy_snapshot is None:
            try:
                with uzi_request_timeout_scope():
                    policy_snapshot = _run_uzi_fetcher_snapshot(
                        query=query,
                        symbol=None,
                        snapshot_type="policy",
                        provider_registry=providers,
                        industry=sector,
                    )
            except Exception as exc:  # noqa: BLE001 - A policy fetch must not invalidate previously completed symbols.
                record_runtime_failure("snapshots.policy", exc)
                policy_snapshot = _fetcher_failure_snapshot(
                    query=query,
                    symbol=None,
                    snapshot_type="policy",
                    exc=exc,
                )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="policy",
                target=sector,
                profile=research_profile,
                snapshot=policy_snapshot,
            )
        snapshots.append(policy_snapshot)

    tasks = [
        (index, symbol, snapshot_type)
        for index, (symbol, snapshot_type) in enumerate(
            (
                pair
                for symbol in resolved_symbols
                for pair in ((symbol, item) for item in requested)
            )
        )
        if snapshot_type in _SYMBOL_SKILLS
        and not (snapshot_type == "policy" and sector)
    ]
    if not tasks:
        snapshots.extend(
            _missing_scope_snapshot(query=query, snapshot_type=snapshot_type)
            for snapshot_type in requested
            if snapshot_type == "sector" and not sector
        )
        return snapshots
    results: dict[int, dict[str, Any]] = {}
    pending_tasks: list[tuple[int, str, str]] = []
    total_tasks = len(tasks)

    def emit_progress(
        *, phase: str, snapshot_type: str, completed: int | None = None
    ) -> None:
        if not callable(progress_callback):
            return
        progress_callback(
            {
                "phase": phase,
                "snapshot_type": snapshot_type,
                "completed": len(results) if completed is None else completed,
                "total": total_tasks,
            }
        )

    for index, symbol, snapshot_type in tasks:
        # Match UZI raw_data resume: basic and both top-level bonus collectors
        # always run, while valid numbered dimensions are reused.
        cached = (
            None
            if symbol in (fixed_basic_by_symbol or {})
            or (_uses_uzi_fetcher(snapshot_type) and not _uses_uzi_resume_cache(snapshot_type))
            else _load_snapshot_cache(
                cache_root=cache_root,
                snapshot_type=snapshot_type,
                target=symbol,
                profile=research_profile,
                allow_expired=_uses_uzi_resume_cache(snapshot_type),
            )
        )
        if cached is None:
            pending_tasks.append((index, symbol, snapshot_type))
        else:
            results[index] = cached
            emit_progress(phase="cache_hit", snapshot_type=snapshot_type)
    if pending_tasks:
        wave_timeout_seconds = _uzi_fetcher_wave_timeout_seconds(research_profile)
        initialize_akshare_js_runtime()

        def store_result(
            index: int,
            symbol: str,
            snapshot_type: str,
            result: dict[str, Any],
        ) -> None:
            result = _bind_historical_failure(result, as_of_date=as_of_date, cutoff_at=cutoff_at)
            if _uses_uzi_fetcher(snapshot_type) and result.get("symbol") != symbol:
                # Provider invocation follows UZI's canonical ticker returned
                # by basic, while ArtifactBoard entity ownership remains the
                # caller's requested symbol across every dimension.
                result = {**result, "symbol": symbol}
            results[index] = result
            if symbol not in (fixed_basic_by_symbol or {}) and (
                not _uses_uzi_fetcher(snapshot_type) or _uses_uzi_resume_cache(snapshot_type)
            ):
                _save_snapshot_cache(
                    cache_root=cache_root,
                    snapshot_type=snapshot_type,
                    target=symbol,
                    profile=research_profile,
                    snapshot=result,
                )
            emit_progress(phase="completed", snapshot_type=snapshot_type)

        # UZI runs dimension 0 first because the dependent macro/industry/
        # futures/policy dimensions consume the resolved real industry.
        basic_tasks = [task for task in pending_tasks if task[2] == "market"]
        for index, symbol, snapshot_type in basic_tasks:
            if _cancelled(cancellation):
                break
            emit_progress(phase="collecting", snapshot_type=snapshot_type)
            if as_of_date is not None:
                result = _run_snapshot_skill_with_deadline(
                    query=query,
                    symbol=symbol,
                    snapshot_type=snapshot_type,
                    provider_registry=providers,
                    dependencies=None,
                    research_profile=research_profile,
                    timeout_seconds=_uzi_per_fetcher_timeout_seconds(snapshot_type),
                    as_of_date=as_of_date,
                    cutoff_at=cutoff_at,
                )
            else:
                result = _run_snapshot_skill(
                    query,
                    symbol,
                    snapshot_type,
                    providers,
                    None,
                    research_profile,
                )
            store_result(index, symbol, snapshot_type, result)
        pending_tasks = [task for task in pending_tasks if task[2] != "market"]
        basic_by_symbol = {
            symbol: {
                **raw,
                **({"_pit_context": dict(results[index]["historical_reconstruction"])}
                   if as_of_date is not None
                   and (results[index].get("historical_reconstruction") or {}).get("safe") is True
                   and (results[index].get("historical_reconstruction") or {}).get("requested_as_of_date") == as_of_date.isoformat()
                   else {}),
            }
            for index, symbol, snapshot_type in tasks
            if snapshot_type == "market"
            and index in results
            and (raw := _uzi_raw_result(results[index])) is not None
        }
        basic_by_symbol.update(deepcopy(dict(fixed_basic_by_symbol or {})))

        def dependency_basic(symbol: str) -> dict[str, Any]:
            raw = basic_by_symbol[symbol]
            # One fixed revision may feed several concurrent dimensions. A
            # native consumer cannot mutate another consumer's fixed input.
            return deepcopy(raw) if fixed_basic_by_symbol is not None else raw

        invocation_symbol_by_symbol = {
            symbol: str(raw.get("ticker") or symbol).strip() or symbol
            for symbol, raw in basic_by_symbol.items()
        }
        cached_material_by_symbol = {
            symbol: results[index]
            for index, symbol, snapshot_type in tasks
            if snapshot_type == "materials" and index in results
        }
        bonus_tasks = [
            task for task in pending_tasks if task[2] in _UZI_BONUS_SNAPSHOT_TYPES
        ]
        wave2_tasks = [
            task for task in pending_tasks if task[2] not in _UZI_BONUS_SNAPSHOT_TYPES
        ]

        # UZI's industry/valuation/capital-flow fetchers share one native
        # mini-racer lane. Bound each call separately so a blocked provider
        # cannot consume the entire wave and queue the remaining dimensions.
        serial_tasks = [
            task
            for task in wave2_tasks
            if _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(task[2]) in _UZI_MINI_RACER_FETCHERS
        ]
        for index, symbol, snapshot_type in serial_tasks:
            dependencies = (
                {"0_basic": dependency_basic(symbol)}
                if symbol in basic_by_symbol
                else None
            )
            invocation_symbol = invocation_symbol_by_symbol.get(symbol, symbol)
            emit_progress(phase="collecting", snapshot_type=snapshot_type)
            if snapshot_type == "capital_flow" and as_of_date is None:
                # A scoped retry is allowed to differ from UZI's full Agent
                # workflow.  The native fetcher scans several all-market
                # institutional datasets before it reaches the target-stock
                # flow endpoint; when that scan times out the Python thread
                # cannot be killed and competes with the fallback for the same
                # EastMoney connection.  Go directly to the bounded recovery
                # chain here.  Full 22-dimension root runs above remain exact
                # native UZI workflows.
                result = _scoped_capital_flow_recovery_snapshot(
                    query=query,
                    symbol=invocation_symbol,
                    provider_registry=providers,
                )
            elif _UZI_MINI_RACER_TIMEOUT_ACTIVE.is_set():
                result = _fetcher_timeout_snapshot(
                    query=query,
                    symbol=invocation_symbol,
                    snapshot_type=snapshot_type,
                    timeout_seconds=_UZI_SERIAL_FETCHER_TIMEOUT_SECONDS,
                    provider_registry=providers,
                    dependencies=dependencies,
                    reason="native serial lane still occupied after an earlier timeout",
                    as_of_date=as_of_date,
                    cutoff_at=cutoff_at,
                )
            else:
                result = _run_snapshot_skill_with_deadline(
                    query=query,
                    symbol=invocation_symbol,
                    snapshot_type=snapshot_type,
                    provider_registry=providers,
                    dependencies=dependencies,
                    research_profile=research_profile,
                    timeout_seconds=_uzi_per_fetcher_timeout_seconds("capital_flow") if snapshot_type == "capital_flow" else _UZI_SERIAL_FETCHER_TIMEOUT_SECONDS,
                    occupies_mini_racer_lane=True,
                    as_of_date=as_of_date,
                    cutoff_at=cutoff_at,
                )
            store_result(index, symbol, snapshot_type, result)
        wave2_tasks = [task for task in wave2_tasks if task not in serial_tasks]

        # UZI's numbered fetchers all belong to one six-worker wave.  Futures
        # remains in that wave but consumes the materials future for the same
        # symbol, so its native call receives the intended dimension-8 input.
        requested_workers = (
            _UZI_MAX_WORKERS if max_workers is None else max(int(max_workers), 1)
        )
        if wave2_tasks:
            executor = ThreadPoolExecutor(
                max_workers=min(requested_workers, len(wave2_tasks)),
                thread_name_prefix="finance-snapshot",
            )
            futures: dict[Any, tuple[int, str, str]] = {}
            material_futures: dict[str, Any] = {}
            futures_tasks = [task for task in wave2_tasks if task[2] == "futures"]
            other_wave2_tasks = [task for task in wave2_tasks if task[2] != "futures"]

            for index, symbol, snapshot_type in other_wave2_tasks:
                dependencies: dict[str, dict[str, Any]] = {}
                if symbol in basic_by_symbol:
                    dependencies["0_basic"] = dependency_basic(symbol)
                invocation_symbol = (
                    invocation_symbol_by_symbol.get(symbol, symbol)
                    if _uses_uzi_fetcher(snapshot_type)
                    else symbol
                )
                if (
                    as_of_date is not None
                    or _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
                    in _UZI_INDIVIDUAL_DEADLINE_FETCHERS
                ):
                    future = submit_budget_context(executor,
                        _run_snapshot_skill_with_deadline,
                        query=query,
                        symbol=invocation_symbol,
                        snapshot_type=snapshot_type,
                        provider_registry=providers,
                        dependencies=dependencies or None,
                        research_profile=research_profile,
                        # LHB and governance have their own bounded source
                        # chains. Use their full per-fetcher allowance here;
                        # a 45s outer wait would override the inner PDF budget.
                        timeout_seconds=(_uzi_per_fetcher_timeout_seconds(snapshot_type)
                                         if snapshot_type in {"lhb", "governance", "policy"} else _UZI_SERIAL_FETCHER_TIMEOUT_SECONDS),
                        as_of_date=as_of_date,
                        cutoff_at=cutoff_at,
                    )
                else:
                    future = submit_budget_context(executor,
                        _run_snapshot_skill,
                        query,
                        invocation_symbol,
                        snapshot_type,
                        providers,
                        dependencies or None,
                        research_profile,
                        *((as_of_date, cutoff_at) if as_of_date is not None else ()),
                    )
                futures[future] = (index, symbol, snapshot_type)
                if snapshot_type == "materials":
                    material_futures[symbol] = future

            def run_futures_task(
                symbol: str,
                invocation_symbol: str,
                material_future: Any | None,
            ) -> dict[str, Any]:
                dependencies: dict[str, dict[str, Any]] = {}
                if symbol in basic_by_symbol:
                    dependencies["0_basic"] = dependency_basic(symbol)
                material_snapshot = None
                if material_future is not None:
                    material_snapshot = material_future.result()
                elif symbol in cached_material_by_symbol:
                    material_snapshot = cached_material_by_symbol[symbol]
                if isinstance(material_snapshot, dict):
                    if _uses_uzi_fetcher("futures"):
                        material_raw = _uzi_raw_result(material_snapshot)
                        if material_raw is not None:
                            dependencies["8_materials"] = {
                                **material_raw,
                                **({"_pit_context": deepcopy(material_snapshot["historical_reconstruction"])}
                                   if as_of_date is not None
                                   and (material_snapshot.get("historical_reconstruction") or {}).get("safe") is True
                                   and material_snapshot["historical_reconstruction"].get("requested_as_of_date") == as_of_date.isoformat()
                                   else {}),
                            }
                    else:
                        dependencies["materials"] = material_snapshot
                elif fixed_materials_by_symbol is not None and symbol in fixed_materials_by_symbol:
                    dependencies["8_materials"] = deepcopy(fixed_materials_by_symbol[symbol])
                if fixed_basic_by_symbol is not None and not isinstance(
                    (dependencies.get("8_materials") or {}).get("data"), Mapping
                ):
                    result = _fetcher_failure_snapshot(query=query, symbol=invocation_symbol,
                        snapshot_type="futures", exc=ValueError("fixed_materials_dependency_missing"))
                    result["dependency_execution"] = {"status": "not_run", "reason_code": "fixed_materials_dependency_missing"}
                    return result
                return _run_snapshot_skill(
                    query,
                    invocation_symbol,
                    "futures",
                    providers,
                    dependencies or None,
                    research_profile,
                    *((as_of_date, cutoff_at) if as_of_date is not None else ()),
                )

            for index, symbol, snapshot_type in futures_tasks:
                future = submit_budget_context(executor,
                    run_futures_task,
                    symbol,
                    invocation_symbol_by_symbol.get(symbol, symbol),
                    material_futures.get(symbol),
                )
                futures[future] = (index, symbol, snapshot_type)

            emit_progress(
                phase="collecting",
                snapshot_type=wave2_tasks[0][2],
            )
            try:
                try:
                    for future in as_completed(
                        futures,
                        timeout=wave_timeout_seconds,
                    ):
                        index, symbol, snapshot_type = futures[future]
                        if _cancelled(cancellation):
                            for pending in futures:
                                pending.cancel()
                            break
                        try:
                            result = future.result(
                                timeout=_uzi_per_fetcher_timeout_seconds(snapshot_type)
                            )
                        except FutureTimeoutError:
                            result = _fetcher_timeout_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                timeout_seconds=_uzi_per_fetcher_timeout_seconds(
                                    snapshot_type
                                ),
                                provider_registry=providers,
                                dependencies={"0_basic": dependency_basic(symbol)} if symbol in basic_by_symbol else None,
                                as_of_date=as_of_date,
                                cutoff_at=cutoff_at,
                            )
                        except Exception as exc:  # noqa: BLE001 - The native source task owns only its dimension.
                            record_runtime_failure("snapshots.fetch", exc)
                            result = _fetcher_failure_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                exc=exc,
                            )
                        store_result(index, symbol, snapshot_type, result)
                except FutureTimeoutError:
                    for future, (index, symbol, snapshot_type) in futures.items():
                        if index in results:
                            continue
                        deps_for_sym = {"0_basic": dependency_basic(symbol)} if symbol in basic_by_symbol else None
                        if future.done() and not future.cancelled():
                            try:
                                result = future.result(
                                    timeout=_uzi_per_fetcher_timeout_seconds(
                                        snapshot_type
                                    )
                                )
                            except FutureTimeoutError:
                                result = _fetcher_timeout_snapshot(
                                    query=query,
                                    symbol=symbol,
                                    snapshot_type=snapshot_type,
                                    timeout_seconds=_uzi_per_fetcher_timeout_seconds(
                                        snapshot_type
                                    ),
                                    provider_registry=providers,
                                    dependencies=deps_for_sym,
                                    as_of_date=as_of_date,
                                    cutoff_at=cutoff_at,
                                )
                            except Exception as exc:  # noqa: BLE001 - A completed source task still has a distinct outcome after a wave timeout.
                                record_runtime_failure("snapshots.fetch_after_deadline", exc)
                                result = _fetcher_failure_snapshot(
                                    query=query,
                                    symbol=symbol,
                                    snapshot_type=snapshot_type,
                                    exc=exc,
                                )
                        else:
                            future.cancel()
                            result = _fetcher_timeout_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                timeout_seconds=wave_timeout_seconds,
                                provider_registry=providers,
                                dependencies=deps_for_sym,
                                as_of_date=as_of_date,
                                cutoff_at=cutoff_at,
                            )
                        store_result(index, symbol, snapshot_type, result)
            finally:
                # Pinned UZI uses a ThreadPoolExecutor context manager, which
                # waits for already-running calls before the profile env can be
                # restored.  Keep the same lifetime guarantee here.
                executor.shutdown(
                    wait=as_of_date is None,
                    cancel_futures=True,
                )

        # Wave 3 is deliberately separate from the 19 numbered fetchers.  The
        # two bonus collectors run for every profile with two workers and the
        # pinned 180-second overall timeout.
        if bonus_tasks and not _cancelled(cancellation):
            executor = ThreadPoolExecutor(
                max_workers=min(2, len(bonus_tasks)),
                thread_name_prefix="finance-snapshot-bonus",
            )
            futures = {}
            for index, symbol, snapshot_type in bonus_tasks:
                dependencies = (
                    {"0_basic": dependency_basic(symbol)}
                    if symbol in basic_by_symbol
                    else None
                )
                invocation_symbol = invocation_symbol_by_symbol.get(symbol, symbol)
                if as_of_date is not None:
                    future = submit_budget_context(executor,
                        _run_snapshot_skill_with_deadline,
                        query=query,
                        symbol=invocation_symbol,
                        snapshot_type=snapshot_type,
                        provider_registry=providers,
                        dependencies=dependencies,
                        research_profile=research_profile,
                        timeout_seconds=_UZI_BONUS_FETCHER_TIMEOUT_SECONDS,
                        as_of_date=as_of_date,
                        cutoff_at=cutoff_at,
                    )
                else:
                    future = submit_budget_context(executor,
                        _run_snapshot_skill,
                        query,
                        invocation_symbol,
                        snapshot_type,
                        providers,
                        dependencies,
                        research_profile,
                    )
                futures[future] = (index, symbol, snapshot_type)
            emit_progress(phase="collecting", snapshot_type=bonus_tasks[0][2])
            try:
                try:
                    for future in as_completed(
                        futures,
                        timeout=_UZI_BONUS_WAVE_TIMEOUT_SECONDS,
                    ):
                        index, symbol, snapshot_type = futures[future]
                        try:
                            result = future.result(
                                timeout=_UZI_BONUS_FETCHER_TIMEOUT_SECONDS
                            )
                        except FutureTimeoutError:
                            result = _fetcher_timeout_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                timeout_seconds=_UZI_BONUS_FETCHER_TIMEOUT_SECONDS,
                                provider_registry=providers,
                                dependencies={"0_basic": dependency_basic(symbol)} if symbol in basic_by_symbol else None,
                                as_of_date=as_of_date,
                                cutoff_at=cutoff_at,
                            )
                        except Exception as exc:  # noqa: BLE001 - A skill failure cannot discard the other completed snapshots.
                            record_runtime_failure("snapshots.skill", exc)
                            result = _fetcher_failure_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                exc=exc,
                            )
                        store_result(index, symbol, snapshot_type, result)
                except FutureTimeoutError:
                    for future, (index, symbol, snapshot_type) in futures.items():
                        if index in results:
                            continue
                        deps_for_sym = {"0_basic": dependency_basic(symbol)} if symbol in basic_by_symbol else None
                        if future.done() and not future.cancelled():
                            try:
                                result = future.result(
                                    timeout=_UZI_BONUS_FETCHER_TIMEOUT_SECONDS
                                )
                            except FutureTimeoutError:
                                result = _fetcher_timeout_snapshot(
                                    query=query,
                                    symbol=symbol,
                                    snapshot_type=snapshot_type,
                                    timeout_seconds=_UZI_BONUS_FETCHER_TIMEOUT_SECONDS,
                                    provider_registry=providers,
                                    dependencies=deps_for_sym,
                                    as_of_date=as_of_date,
                                    cutoff_at=cutoff_at,
                                )
                            except Exception as exc:  # noqa: BLE001 - Retain the actual error from a skill completed before cancellation.
                                record_runtime_failure("snapshots.skill_after_deadline", exc)
                                result = _fetcher_failure_snapshot(
                                    query=query,
                                    symbol=symbol,
                                    snapshot_type=snapshot_type,
                                    exc=exc,
                                )
                        else:
                            future.cancel()
                            result = _fetcher_timeout_snapshot(
                                query=query,
                                symbol=symbol,
                                snapshot_type=snapshot_type,
                                timeout_seconds=_UZI_BONUS_WAVE_TIMEOUT_SECONDS,
                                provider_registry=providers,
                                dependencies=deps_for_sym,
                                as_of_date=as_of_date,
                                cutoff_at=cutoff_at,
                            )
                        store_result(index, symbol, snapshot_type, result)
            finally:
                executor.shutdown(
                    wait=as_of_date is None,
                    cancel_futures=True,
                )
    snapshots.extend(
        results[index] for index, _symbol, _snapshot_type in tasks if index in results
    )
    snapshots.extend(
        _missing_scope_snapshot(query=query, snapshot_type=snapshot_type)
        for snapshot_type in requested
        if snapshot_type == "sector" and not sector
    )
    return snapshots


def _run_snapshot_skill_with_deadline(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    provider_registry: VendorProviderRegistry,
    dependencies: dict[str, dict[str, Any]] | None,
    timeout_seconds: float,
    research_profile: str | None = None,
    occupies_mini_racer_lane: bool = False,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="uzi-serial-fetcher"
    )
    context_args = (as_of_date, cutoff_at) if as_of_date is not None else ()
    deadline = monotonic() + timeout_seconds
    # End optional enrichment before the hard outer wait so acquired evidence
    # can be projected and returned. Keep the existing 45s collection ceiling.
    return_margin = min(0.5, timeout_seconds * 0.1)

    def run_with_collection_budget():
        remaining = deadline - monotonic() - return_margin
        if remaining <= 0:
            raise FutureTimeoutError("collection deadline reached before source start")
        with uzi_request_timeout_scope(total_timeout_seconds=remaining):
            return _run_snapshot_skill(
                query, symbol, snapshot_type, provider_registry, dependencies,
                research_profile, *context_args,
            )

    future = submit_budget_context(executor,
        run_with_collection_budget,
    )
    try:
        return future.result(timeout=timeout_seconds)
    except FutureTimeoutError:
        if occupies_mini_racer_lane:
            _UZI_MINI_RACER_TIMEOUT_ACTIVE.set()

        def release_lane(_future) -> None:
            if occupies_mini_racer_lane:
                _UZI_MINI_RACER_TIMEOUT_ACTIVE.clear()

        future.add_done_callback(release_lane)
        future.cancel()
        return _bind_historical_failure(_fetcher_timeout_snapshot(
            query=query,
            symbol=symbol,
            snapshot_type=snapshot_type,
            timeout_seconds=timeout_seconds,
            provider_registry=provider_registry,
            dependencies=dependencies,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        ), as_of_date=as_of_date, cutoff_at=cutoff_at)
    finally:
        # Provider calls have their own transport deadlines but Python cannot
        # forcibly kill an in-flight thread.  Do not block the report response;
        # the event above keeps later runs from queueing behind it meanwhile.
        executor.shutdown(wait=False, cancel_futures=True)


def _run_snapshot_skill(
    query: str,
    symbol: str,
    snapshot_type: str,
    provider_registry: VendorProviderRegistry | None = None,
    dependencies: dict[str, dict[str, Any]] | None = None,
    research_profile: str | None = None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    try:
        if as_of_date is not None:
            skill_cls = _SYMBOL_SKILLS[snapshot_type]
            skill = _instantiate_skill(skill_cls, provider_registry)
            kwargs: dict[str, Any] = {"query": query, "symbol": symbol}
            parameters = inspect.signature(skill.run).parameters
            if "as_of_date" not in parameters:
                return _historical_capability_gap_snapshot(
                    query=query,
                    symbol=symbol,
                    snapshot_type=snapshot_type,
                    as_of_date=as_of_date,
                    cutoff_at=cutoff_at,
                )
            if "dependencies" in parameters:
                kwargs["dependencies"] = dependencies or {}
            kwargs["as_of_date"] = as_of_date
            if "cutoff_at" in parameters:
                kwargs["cutoff_at"] = cutoff_at
            # Historical adapters often delegate to AkShare functions whose
            # internal requests omit a timeout.  The current/native root route
            # already installs this guard; PIT collection must do the same or
            # one TLS handshake can keep a whole 220-slot fund job alive
            # indefinitely.
            with uzi_request_timeout_scope(
                total_timeout_seconds=_uzi_per_fetcher_timeout_seconds(snapshot_type)
            ):
                snapshot = dict(normalize_json_value(skill.run(**kwargs)))
            return _annotate_point_in_time_snapshot(
                snapshot,
                snapshot_type=snapshot_type,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            )
        if _uses_uzi_fetcher(snapshot_type):
            raw_basic = (dependencies or {}).get("0_basic") or {}
            industry = (
                str((raw_basic.get("data") or {}).get("industry") or "").strip() or None
            )
            request_scope_kwargs = (
                {
                    "timeout_seconds": _UZI_SIMILAR_STOCKS_HTTP_TIMEOUT_SECONDS,
                    "total_timeout_seconds": _UZI_SIMILAR_STOCKS_TOTAL_TIMEOUT_SECONDS,
                }
                if snapshot_type == "similar_stocks"
                else {}
            )
            with uzi_request_timeout_scope(**request_scope_kwargs):
                return dict(
                    normalize_json_value(
                        _run_uzi_fetcher_snapshot(
                            query=query,
                            symbol=symbol,
                            snapshot_type=snapshot_type,
                            provider_registry=provider_registry,
                            industry=industry,
                            dependencies=dependencies,
                            research_profile=research_profile,
                        )
                    )
                )
        skill_cls = _SYMBOL_SKILLS[snapshot_type]
        skill = _instantiate_skill(skill_cls, provider_registry)
        kwargs: dict[str, Any] = {"query": query, "symbol": symbol}
        if "dependencies" in inspect.signature(skill.run).parameters:
            kwargs["dependencies"] = dependencies or {}
        return dict(normalize_json_value(skill.run(**kwargs)))
    except Exception as exc:  # noqa: BLE001 - Bind a single failing skill to its requested historical cutoff.
        record_runtime_failure("snapshots.run_skill", exc)
        return _bind_historical_failure(_fetcher_failure_snapshot(
            query=query,
            symbol=symbol,
            snapshot_type=snapshot_type,
            exc=exc,
        ), as_of_date=as_of_date, cutoff_at=cutoff_at)


def _bind_historical_failure(snapshot, *, as_of_date, cutoff_at):
    if as_of_date is None:
        return snapshot
    from research_system.market_data.historical import historical_failure_snapshot
    dimension = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot.get("snapshot_type"), snapshot.get("snapshot_type"))
    return historical_failure_snapshot(
        snapshot, dimension=dimension, as_of_date=as_of_date, cutoff_at=cutoff_at,
    ) or snapshot


def _historical_capability_gap_snapshot(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    as_of_date: date,
    cutoff_at: datetime | None,
) -> dict[str, Any]:
    """Return an explicit non-fabricated result for a live-only skill.

    A historical request must never run a live-only provider and then stamp
    its response with the requested date.  Keeping this as a normal snapshot
    lets collection diagnostics explain the capability gap without losing the
    attempted slot.
    """

    dimension = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type, snapshot_type)
    retrieved_at = datetime.now(timezone.utc).isoformat()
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


def _annotate_point_in_time_snapshot(
    snapshot: dict[str, Any],
    *,
    snapshot_type: str,
    as_of_date: date,
    cutoff_at: datetime | None,
) -> dict[str, Any]:
    """Attach a verifiable PIT envelope to a source-bounded skill result.

    Historical collection deliberately bypasses the live UZI process router.
    The compatibility envelope below keeps the exact field names consumed by
    UZI's integrity gate while retaining the richer provider facts alongside
    it for Cognitrade auditing.
    """

    from research_system.market_data.historical import capability_for_dimension

    prepared = dict(snapshot)
    facts = dict(prepared.get("facts") or {})
    projected = _point_in_time_uzi_projection(snapshot_type, facts)
    source = dict(prepared.get("source") or {})
    provider_id = str(
        source.get("provider_id") or source.get("source_id") or snapshot_type
    )
    dimension = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type, snapshot_type)
    capability = capability_for_dimension(dimension)
    start = as_of_date - timedelta(days=max(0, capability.window_days))
    # These adapters declare the actual request/filter window. A capability's
    # maximum lookback must not be presented as a successfully queried range.
    if isinstance(facts.get("query_window"), dict):
        window = facts["query_window"]
        actual_start = date.fromisoformat(window["start"])
        actual_end = date.fromisoformat(window["end"])
        if not start <= actual_start <= actual_end == as_of_date:
            raise ValueError(
                f"{snapshot_type} query window does not match requested PIT range"
            )
        start = actual_start
    retrieved_at = datetime.now(timezone.utc).isoformat()
    availability = str(facts.get("availability") or "").strip().lower()
    if availability not in _UNAVAILABLE_QUALITY_STATUSES and projected:
        availability = "available"
    elif not availability:
        availability = "data_gap"
    existing_envelope = facts.get("_uzi_raw_result")
    if not isinstance(existing_envelope, dict):
        facts["_uzi_raw_result"] = {
            "ticker": prepared.get("symbol"),
            "data": projected,
            "source": provider_id,
            "fallback": bool(prepared.get("fallback_applied")),
            **(
                {}
                if availability == "available"
                else {"error": prepared.get("degrade_reason") or availability}
            ),
        }
    elif snapshot_type in {"market", "kline"}:
        # Keep the public native envelope in step with compatibility aliases;
        # the original provider facts remain available beside this projection.
        native_data = _native_contract_aliases(
            snapshot_type, dict(existing_envelope.get("data") or {})
        )
        if snapshot_type == "market":
            for field in projected:
                if _missing_dimension_value(native_data.get(field)) and not _missing_dimension_value(projected.get(field)):
                    native_data[field] = projected[field]
        facts["_uzi_raw_result"] = {**existing_envelope, "data": native_data}
    field_sources = dict(prepared.get("field_sources") or {})
    native_sources = dict((facts.get("_uzi_raw_result") or {}).get("field_sources") or {})
    projection_aliases = {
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
    for field, original_path in projection_aliases.items():
        if _missing_dimension_value(projected.get(field)):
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
            if not _missing_dimension_value(projected.get(field)):
                native_sources.setdefault(field, {"provider": provider, "origin": "derived",
                    "method": "pinned_uzi_kline_calculation", "source_fields": ["history.bars"]})
                field_sources.setdefault(field, native_sources[field])
    prepared["field_sources"] = field_sources
    facts["_uzi_raw_result"] = {
        **facts["_uzi_raw_result"], "field_sources": native_sources
    }
    facts["availability"] = availability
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
    prepared.update(
        {
            "snapshot_date": as_of_date.isoformat(),
            "retrieved_at": retrieved_at,
            "facts": facts,
            "source_trace": trace,
            "quality_status": (
                "partial"
                if availability == "available" and capability.current_only_fields
                else availability
            ),
            "degraded": availability != "available"
            or bool(capability.current_only_fields),
            "degrade_reason": (
                "historical_optional_fields_unavailable"
                if availability == "available" and capability.current_only_fields
                else prepared.get("degrade_reason")
            ),
            "missing_fields": list(prepared.get("missing_fields") or [])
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
                "proof_basis": proof_basis,
            },
            "field_coverage": {
                "recoverable_fields": list(capability.recoverable_fields),
                "current_only_fields": list(capability.current_only_fields),
                "present_fields": sorted(
                    field
                    for field in capability.recoverable_fields
                    if not _missing_dimension_value(projected.get(field))
                ),
            },
        }
    )
    return _apply_dimension_quality_contract(prepared)


def _declared_ohlcv_adjustment(history: dict[str, Any]) -> str | None:
    """Only an explicit raw request proves raw prices; absence proves nothing."""
    adjustment = history.get("adjust")
    if adjustment is None:
        return None
    return "none" if adjustment == "" else str(adjustment)


def _native_contract_aliases(
    snapshot_type: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Expose native names for observations already present, without refetching."""
    projected = dict(data)
    if snapshot_type == "market" and _missing_dimension_value(projected.get("market_cap")):
        market_cap = _finite_float(projected.get("market_cap_raw"))
        if market_cap is not None:
            # Native basic uses 亿 for display and retains full CNY precision
            # separately in market_cap_raw. Never alias raw yuan as plain 亿.
            projected["market_cap"] = f"{market_cap / 1e8:.2f}亿"
    if snapshot_type == "kline" and _missing_dimension_value(projected.get("kline_daily")):
        bars = projected.get("ohlcv")
        if isinstance(bars, list) and bars:
            projected["kline_daily"] = deepcopy(bars)
    return projected


def _point_in_time_uzi_projection(
    snapshot_type: str, facts: dict[str, Any]
) -> dict[str, Any]:
    """Project provider facts into UZI's public per-dimension data shape."""

    preferred = facts.get("_uzi_raw_result")
    if isinstance(preferred, dict) and isinstance(preferred.get("_source"), dict):
        if preferred["_source"].get("source_id") in {"tushare", "tushare_proxy"} or (
            snapshot_type == "valuation" and preferred.get("_valuation_source_policy")
        ):
            return _native_contract_aliases(snapshot_type, dict(preferred.get("data") or {}))

    if snapshot_type == "market":
        overview = dict(facts.get("market_overview") or {})
        history = dict(facts.get("market_hist") or {})
        latest = dict(history.get("latest_bar") or {})
        return _native_contract_aliases(snapshot_type, {
            **{key: overview[key] for key in (
                "full_name", "actual_controller", "chairman", "legal_rep", "reg_asset",
                "office", "website", "province", "city", "employees", "main_business", "business_scope",
                "turnover_rate", "amplitude", "volume", "turnover", "free_shares", "dividend_yield_ttm",
                "name_en", "staff_num", "intro", "office_address", "float_shares", "bps",
                "high_52w", "low_52w", "ytd_return_pct", "volume_unit", "legal_rep", "registered_capital_cny",
            ) if overview.get(key) is not None},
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
        })
    if snapshot_type == "fundamental":
        return _point_in_time_financial_projection(facts)
    if snapshot_type == "kline":
        from research_system.adapters.vendors.uzi_kline_projection import native_kline_data
        history = dict(facts.get("history") or facts.get("market_hist") or {})
        bars = [
            dict(row)
            for row in list(history.get("bars") or [])
            if isinstance(row, dict)
        ]
        return _native_contract_aliases(snapshot_type, {
            **_point_in_time_kline_indicators(bars),
            **native_kline_data(bars),
            "ohlcv": bars,
            "ohlcv_adjustment": _declared_ohlcv_adjustment(history),
        })
    if snapshot_type == "valuation":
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
    return {
        key: value
        for key, value in facts.items()
        if not str(key).startswith("_") and key != "availability"
    }


def _point_in_time_financial_projection(facts: dict[str, Any]) -> dict[str, Any]:
    history = [
        dict(row)
        for row in list(facts.get("financial_abstract_history") or [])
        if isinstance(row, dict)
    ]
    years: list[str] = []
    revenue: list[Any] = []
    profit: list[Any] = []
    roe: list[Any] = []
    aliases = {
        "year": ("报告期", "报告日期", "report_date", "period", "年份"),
        "revenue": ("营业总收入", "营业收入", "revenue"),
        "profit": ("归母净利润", "净利润", "net_profit"),
        "roe": ("净资产收益率", "加权净资产收益率", "roe"),
    }

    def first(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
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
            _point_in_time_financial_number(
                first(row, aliases["revenue"]),
                monetary_yi=True,
            )
        )
        profit.append(
            _point_in_time_financial_number(
                first(row, aliases["profit"]),
                monetary_yi=True,
            )
        )
        roe.append(_point_in_time_financial_number(first(row, aliases["roe"])))
    return {
        "financial_years": years,
        "revenue_history": revenue,
        "net_profit_history": profit,
        "roe_history": roe,
        "financial_health": facts.get("financial_health") or {},
        "raw": facts.get("financial_abstract") or {},
        **dict(facts.get("financial_data") or {}),
    }


def _point_in_time_financial_number(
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
    try:
        parsed = float(text) * multiplier
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _point_in_time_kline_indicators(bars: list[dict[str, Any]]) -> dict[str, Any]:
    closes = [
        value
        for row in bars
        if (value := _finite_float(row.get("close") or row.get("收盘"))) is not None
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
    if ma200 is None or ma200_previous is None:
        stage = "insufficient_history"
    elif latest > ma200 and ma200 > ma200_previous:
        stage = "Stage 2"
    elif latest < ma200 and ma200 < ma200_previous:
        stage = "Stage 4"
    elif ma200 >= ma200_previous:
        stage = "Stage 1"
    else:
        stage = "Stage 3"
    if ma20 is None or ma60 is None or ma200 is None:
        alignment = "insufficient_history"
    elif ma20 > ma60 > ma200:
        alignment = "bullish"
    elif ma20 < ma60 < ma200:
        alignment = "bearish"
    else:
        alignment = "mixed"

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


def _finite_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _historical_percentile(rows: list[Any], current: Any, field: str) -> float | None:
    current_value = _finite_float(current)
    if current_value is None:
        return None
    values = [
        parsed
        for row in rows
        if isinstance(row, dict)
        and (parsed := _finite_float(row.get(field))) is not None
        and parsed > 0
    ]
    if not values:
        return None
    return round(100 * sum(value <= current_value for value in values) / len(values), 2)


def _uses_uzi_fetcher(snapshot_type: str) -> bool:
    return snapshot_type in _UZI_FETCHER_BY_SNAPSHOT_TYPE and _SYMBOL_SKILLS.get(
        snapshot_type
    ) is _CANONICAL_SYMBOL_SKILLS.get(snapshot_type)


def _uses_uzi_resume_cache(snapshot_type: str) -> bool:
    return _uses_uzi_fetcher(snapshot_type) and snapshot_type not in {
        "market",
        *_UZI_BONUS_SNAPSHOT_TYPES,
    }


def _project_uzi_symbol_snapshot(
    *,
    query: str,
    requested_symbol: str,
    snapshot_type: str,
    symbol_result: dict[str, Any],
) -> dict[str, Any]:
    """Project one requested Artifact without changing UZI's raw envelope."""

    fetcher_id = _UZI_FETCHER_BY_SNAPSHOT_TYPE[snapshot_type]
    dimensions = (
        symbol_result.get("dimensions")
        if isinstance(symbol_result.get("dimensions"), dict)
        else {}
    )
    raw_result = dimensions.get(fetcher_id)
    if not isinstance(raw_result, dict):
        raw_result = None
    # SKILL wave 3 produces root lists, not numbered dimensions. Preserve its
    # separately captured source envelope so [] on failure is not success.
    bonus_results = symbol_result.get("_uzi_bonus_results") or {}
    bonus_key = {"fund_holders": "fund_managers", "similar_stocks": "similar_stocks"}.get(snapshot_type)
    if bonus_key and isinstance(bonus_results, dict) and isinstance(bonus_results.get(bonus_key), dict):
        raw_result = bonus_results[bonus_key]
    execution = (
        dict(symbol_result.get("_uzi_execution") or {})
        if isinstance(symbol_result.get("_uzi_execution"), dict)
        else {"lane": "unknown", "fallback_reason": None}
    )
    lane = str(execution.get("lane") or "unknown")
    execution = {
        "lane": lane,
        "fallback_reason": execution.get("fallback_reason"),
        **({"input_contract": execution["input_contract"]} if execution.get("input_contract") else {}),
        **({"search_budget": execution["search_budget"]} if isinstance(execution.get("search_budget"), dict) else {}),
    }

    top_level_fields = {
        key: {
            "present": key in symbol_result,
            "value": symbol_result.get(key),
        }
        for key in ("fund_managers", "similar_stocks")
    }
    root_fields = {
        key: {
            "present": key in symbol_result,
            "value": symbol_result.get(key),
        }
        for key in ("ticker", "market", "code", "full", "fetched_at")
    }
    data = (
        dict(raw_result.get("data") or {})
        if raw_result is not None and isinstance(raw_result.get("data"), dict)
        else {}
    )
    bonus_field = {
        "fund_holders": "fund_managers",
        "similar_stocks": "similar_stocks",
    }.get(snapshot_type)
    bonus_present = False
    bonus_value: Any = None
    if bonus_field is not None:
        spill = top_level_fields[bonus_field]
        bonus_present = bool(spill["present"])
        bonus_value = spill["value"]
        if bonus_present:
            data[bonus_field] = bonus_value

    bonus_result = (
        bonus_value
        if isinstance(bonus_value, dict)
        and "data" in bonus_value
        and ("source" in bonus_value or isinstance(bonus_value.get("_pipeline"), dict))
        else None
    )
    diagnostic_result = raw_result if raw_result is not None else bonus_result
    pipeline_meta = (
        diagnostic_result.get("_pipeline")
        if diagnostic_result is not None and isinstance(diagnostic_result.get("_pipeline"), dict)
        else {}
    )
    error = str(
        (diagnostic_result or {}).get("error")
        or (pipeline_meta.get("error") if pipeline_meta.get("quality") in {None, "", "error"} else "")
        or ("fetcher timed out" if (diagnostic_result or {}).get("_timeout") else "")
    ).strip()
    if raw_result is not None:
        availability = "available" if data and not error else "data_gap"
        source_text = str(raw_result.get("source") or f"uzi:{fetcher_id}").strip()
        dimension_fallback = bool(raw_result.get("fallback"))
    elif bonus_field is not None:
        # Legacy has no bonus dimension envelopes. Pipeline failures can spill
        # a DimResult at symbol-root: preserve that original value, but expose
        # its failure rather than mistaking a non-null envelope for success.
        # Keep [] and None distinct in `_uzi_top_level_fields`.
        availability = (
            "available" if bonus_present and bonus_value is not None and not error else "data_gap"
        )
        source_text = str((bonus_result or {}).get("source") or f"uzi:{lane}:top_level:{bonus_field}")
        dimension_fallback = bool((bonus_result or {}).get("fallback"))
        if not bonus_present or bonus_value is None:
            error = error or f"{fetcher_id}_missing_from_{lane}_collection"
    else:
        availability = "data_gap"
        source_text = f"uzi:{lane}:missing:{fetcher_id}"
        dimension_fallback = True
        error = f"{fetcher_id}_missing_from_{lane}_collection"

    quality_floor, pipeline_gaps, pipeline_reasons = _uzi_pipeline_quality_floor(
        snapshot_type=snapshot_type,
        symbol=str(
            symbol_result.get("full") or symbol_result.get("ticker") or requested_symbol
        ),
        data=data,
        pipeline_meta=pipeline_meta,
        error=error,
    )
    if bonus_field and (bonus_value is None or (raw_result or {}).get("_timeout")):
        availability = "data_gap"
    availability = _apply_quality_floor(availability, quality_floor)

    fallback_reason = execution.get("fallback_reason")
    fallback_applied = dimension_fallback or bool(fallback_reason)
    actual_source = dict((diagnostic_result or {}).get("_source") or {})
    native_source_trace = list((diagnostic_result or {}).get("_source_trace") or []) + [
        {
            "source_id": source_text,
            "provider_id": actual_source.get("provider_id") or f"uzi_3_9_2.{fetcher_id}",
            "status": availability,
            "fallback": fallback_applied,
            **({"error_type": error.split(":", 1)[0]} if error else {}),
        }
    ]
    facts: dict[str, Any] = {
        **data,
        "availability": availability,
        "_uzi_fetcher_id": fetcher_id,
        "_uzi_execution": execution,
        "_uzi_root_fields": root_fields,
        "_uzi_source_trace": native_source_trace,
        "_uzi_top_level_fields": top_level_fields,
    }
    if raw_result is not None:
        facts["_uzi_raw_result"] = raw_result

    if snapshot_type == "market":
        facts["market_overview"] = {
            "security_name": data.get("name"),
            "industry": data.get("industry"),
            "latest_bar": {
                "close": data.get("price"),
                "pct_change": data.get("change_pct"),
            },
            "valuation": {
                "pe_ttm": data.get("pe_ttm"),
                "pb": data.get("pb"),
                "market_cap": data.get("market_cap_raw") or data.get("market_cap"),
            },
        }
    elif snapshot_type == "fundamental":
        facts["financial_abstract"] = data
    elif snapshot_type == "kline":
        facts["history"] = data

    basic = dimensions.get("0_basic")
    basic_data = (
        basic.get("data")
        if isinstance(basic, dict) and isinstance(basic.get("data"), dict)
        else {}
    )
    industry = str(basic_data.get("industry") or "").strip() or None
    retrieved_at = datetime.now(timezone.utc).isoformat()
    return {
        "snapshot_type": snapshot_type,
        "symbol": requested_symbol,
        "sector": industry
        if snapshot_type in {"macro", "industry", "policy"}
        else None,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": availability,
        "degraded": availability != "available",
        "degrade_reason": error
        or (
            pipeline_reasons[0]
            if pipeline_reasons
            else (None if availability == "available" else f"{fetcher_id}_data_missing")
        ),
        "degrade_reasons": pipeline_reasons,
        "missing_fields": pipeline_gaps
        or ([] if availability == "available" else [snapshot_type]),
        "fallback_applied": fallback_applied,
        "field_sources": dict((diagnostic_result or {}).get("field_sources") or {}),
        "source": {
            "skill": f"uzi_{snapshot_type}_snapshot_skill",
            "vendor": "UZI-Skill",
            "provider_id": actual_source.get("provider_id") or f"uzi_3_9_2.{fetcher_id}",
            "source_id": source_text,
            "chain_position": 0,
            "dim": snapshot_type,
            "from_cache": bool(pipeline_meta.get("cached")),
            **actual_source,
        },
        "source_trace": native_source_trace,
    }


def _run_uzi_fetcher_snapshot(
    *,
    query: str,
    symbol: str | None,
    snapshot_type: str,
    provider_registry: VendorProviderRegistry | None,
    industry: str | None = None,
    dependencies: dict[str, dict[str, Any]] | None = None,
    research_profile: str | None = None,
) -> dict[str, Any]:
    fetcher_id = _UZI_FETCHER_BY_SNAPSHOT_TYPE[snapshot_type]
    settings = (
        provider_registry.settings
        if provider_registry is not None
        else Settings.from_env(Path(__file__).resolve().parents[3])
    )
    runtime = Uzi392FetcherRuntime(workspace_root=settings.workspace_root)
    install_baostock_socket_safety(
        timeout_seconds=getattr(
            settings,
            "baostock_socket_timeout_seconds",
            DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS,
        )
    )
    options: dict[str, Any] | None = None
    if fetcher_id == "6_fund_holders":
        profile_stats_top_n = {"lite": 5, "medium": 20, "deep": 100}
        options = {
            "fund_stats_top_n": profile_stats_top_n.get(
                str(research_profile or "").strip().lower(),
                20,
            )
        }
    elif fetcher_id == "19_contests":
        allowlist = {
            str(item).strip().lower() for item in settings.sensitive_source_allowlist
        }
        xueqiu_enabled = (
            settings.sensitive_sources_enabled
            and "xueqiu" in allowlist
            and bool(settings.xueqiu_cookie)
        )
        options = {
            "cognitrade_xueqiu_policy": {
                "enabled": xueqiu_enabled,
                "cookie": settings.xueqiu_cookie if xueqiu_enabled else None,
            }
        }
    collect_kwargs = {
        "ticker": str(symbol or "").strip(),
        "industry": industry,
        "dependencies": dependencies,
        "options": options,
    }
    if fetcher_id in _UZI_MINI_RACER_FETCHERS:
        # Preserve the established on-demand path for API/quick-scan callers.
        # Full reports bypass this host wave and use collect_symbol(), whose
        # pinned v3/legacy orchestrators own their mini-racer behavior.
        with _UZI_MINI_RACER_LOCK:
            result = runtime.collect(fetcher_id, **collect_kwargs)
    else:
        result = runtime.collect(fetcher_id, **collect_kwargs)
    data = (
        dict(result.get("data") or {}) if isinstance(result.get("data"), dict) else {}
    )
    error = str(result.get("error") or "").strip()
    availability = "available" if data and not error else "data_gap"
    source_text = str(result.get("source") or f"uzi:{fetcher_id}").strip()
    actual_source = dict(result.get("_source") or {})
    facts: dict[str, Any] = {
        **data,
        "availability": availability,
        "_uzi_fetcher_id": fetcher_id,
        "_uzi_raw_result": result,
    }
    # Compatibility projections are derived only from the exact UZI payload;
    # no values are invented. Downstream UZI parity work reads the raw object.
    if snapshot_type == "market":
        facts["market_overview"] = {
            "security_name": data.get("name"),
            "industry": data.get("industry"),
            "latest_bar": {
                "close": data.get("price"),
                "pct_change": data.get("change_pct"),
            },
            "valuation": {
                "pe_ttm": data.get("pe_ttm"),
                "pb": data.get("pb"),
                "market_cap": data.get("market_cap_raw") or data.get("market_cap"),
            },
        }
    elif snapshot_type == "fundamental":
        facts["financial_abstract"] = data
    elif snapshot_type == "kline":
        facts["history"] = data
    retrieved_at = datetime.now(timezone.utc).isoformat()
    # UZI fetchers do not all return the same ticker spelling: some return
    # ``002371.SZ`` while others echo ``002371``.  The ArtifactBoard entity
    # key must remain the caller's requested symbol so the twenty dimensions
    # are not split into separate stock analyses.  The untouched upstream
    # ticker remains available inside ``_uzi_raw_result``.
    target_symbol = str(symbol or result.get("ticker") or "").strip() or None
    snapshot = {
        "snapshot_type": snapshot_type,
        "symbol": target_symbol,
        "sector": industry
        if snapshot_type in {"macro", "industry", "policy"}
        else None,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": availability,
        "degraded": availability != "available",
        "degrade_reason": error or (None if data else f"{fetcher_id}_data_missing"),
        "missing_fields": [] if availability == "available" else [snapshot_type],
        "fallback_applied": bool(result.get("fallback")),
        "field_sources": dict(result.get("field_sources") or {}),
        "source": {
            "skill": f"uzi_{snapshot_type}_snapshot_skill",
            "vendor": "UZI-Skill",
            "provider_id": actual_source.get("provider_id") or f"uzi_3_9_2.{fetcher_id}",
            "source_id": source_text,
            "chain_position": 0,
            "dim": snapshot_type,
            "from_cache": False,
            **actual_source,
        },
        "source_trace": list(result.get("_source_trace") or []) + [
            {
                "source_id": source_text,
                "provider_id": actual_source.get("provider_id") or f"uzi_3_9_2.{fetcher_id}",
                "status": availability,
                "fallback": bool(result.get("fallback")),
                **({"error_type": error.split(":", 1)[0]} if error else {}),
            }
        ],
    }
    if snapshot_type == "market" and not _positive_dimension_value(data.get("price")):
        snapshot = _recover_market_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=target_symbol,
            provider_registry=provider_registry,
        )
    elif (
        snapshot_type == "kline"
        and len(data.get("ohlcv") or data.get("bars") or data.get("candles_60d") or [])
        < 260
    ):
        snapshot = _recover_kline_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=target_symbol,
            provider_registry=provider_registry,
        )
    elif snapshot_type == "valuation" and not _valuation_has_core(data):
        snapshot = _recover_valuation_snapshot(
            snapshot=snapshot,
            dependencies=dependencies,
        )
    elif (
        snapshot_type == "capital_flow"
        and "main_fund_flow_20d" in data
        and not list(data.get("main_fund_flow_20d") or [])
    ):
        snapshot = _recover_capital_flow_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=target_symbol,
            provider_registry=provider_registry,
        )
    elif (
        snapshot_type == "governance"
        and ("pledge" in data or "insider_trades_1y" in data)
        and not isinstance(data.get("source_coverage"), dict)
    ):
        snapshot = _recover_governance_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=target_symbol,
            provider_registry=provider_registry,
        )
    elif (
        snapshot_type == "lhb"
        and data.get("lhb_count_30d") == 0
        and not list(data.get("lhb_records") or [])
    ):
        snapshot = _recover_lhb_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=target_symbol,
            provider_registry=provider_registry,
        )
    return _apply_dimension_quality_contract(snapshot)


def _fetcher_timeout_snapshot(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    timeout_seconds: float,
    provider_registry: VendorProviderRegistry | None = None,
    dependencies: dict[str, dict[str, Any]] | None = None,
    reason: str | None = None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    fetcher_id = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    reason = reason or f"fetcher timeout > {timeout_seconds:g}s"
    raw_result = {
        "ticker": symbol,
        "data": {},
        "_timeout": True,
        "fallback": True,
        "error": reason,
        "source": "timeout",
    }
    facts: dict[str, Any] = {
        "availability": "data_gap",
        "_uzi_raw_result": raw_result,
    }
    if fetcher_id:
        facts["_uzi_fetcher_id"] = fetcher_id
    retrieved_at = datetime.now(timezone.utc).isoformat()
    provider_id = f"uzi_3_9_2.{fetcher_id}" if fetcher_id else snapshot_type
    snapshot = {
        "snapshot_type": snapshot_type,
        "symbol": symbol,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": "data_gap",
        "degraded": True,
        "degrade_reason": reason,
        "missing_fields": [snapshot_type],
        "fallback_applied": True,
        "wave_timing": {
            "dimension": fetcher_id or snapshot_type,
            "symbol": symbol,
            "timed_out": True,
            "wave_timeout_seconds": float(timeout_seconds),
            "wave_deadline_remaining_s": 0.0,
        },
        "source": {
            "skill": f"uzi_{snapshot_type}_snapshot_skill",
            "vendor": "UZI-Skill",
            "provider_id": provider_id,
            "source_id": "timeout",
            "chain_position": 0,
            "dim": snapshot_type,
            "from_cache": False,
        },
        "source_trace": [
            {
                "source_id": "timeout",
                "provider_id": provider_id,
                "status": "data_gap",
                "fallback": True,
                "error_type": "fetcher_wave_timeout",
            }
        ],
    }
    handled_recovery_types = {
        "market",
        "kline",
        "valuation",
        "capital_flow",
        "governance",
        "lhb",
    }
    if snapshot_type == "market":
        snapshot = _recover_market_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=symbol,
            provider_registry=provider_registry,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    elif snapshot_type == "kline":
        snapshot = _recover_kline_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=symbol,
            provider_registry=provider_registry,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    elif snapshot_type == "valuation":
        snapshot = _recover_valuation_snapshot(
            snapshot=snapshot,
            dependencies=dependencies,
            as_of_date=as_of_date,
        )
    elif snapshot_type == "capital_flow":
        snapshot = _recover_capital_flow_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=symbol,
            provider_registry=provider_registry,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    elif snapshot_type == "governance":
        snapshot = _recover_governance_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=symbol,
            provider_registry=provider_registry,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    elif snapshot_type == "lhb":
        snapshot = _recover_lhb_snapshot(
            snapshot=snapshot,
            query=query,
            symbol=symbol,
            provider_registry=provider_registry,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    elif as_of_date is not None:
        receipt = _build_historical_recovery_receipt(
            status="disabled_in_historical_mode",
            dimension=fetcher_id or snapshot_type,
            as_of_date=as_of_date,
            rejection_reason="no_historical_recovery_handler_for_dimension",
        )
        snapshot = _attach_historical_recovery_receipt(snapshot, receipt)
    checked = _apply_dimension_quality_contract(snapshot)
    if as_of_date is not None:
        receipt = checked.get("historical_recovery_receipt")
        if (
            snapshot_type in handled_recovery_types
            and not isinstance(receipt, Mapping)
        ):
            receipt = _build_historical_recovery_receipt(
                status="rejected",
                dimension=fetcher_id or snapshot_type,
                as_of_date=as_of_date,
                rejection_reason="missing_historical_recovery_receipt",
            )
            checked = _attach_historical_recovery_receipt(checked, receipt)
        if isinstance(receipt, Mapping) and receipt.get("status") == "passed":
            return _annotate_point_in_time_snapshot(
                checked,
                snapshot_type=snapshot_type,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            )
        return _bind_historical_failure(
            checked,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    return checked


def _scoped_capital_flow_recovery_snapshot(
    *,
    query: str,
    symbol: str,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    """Run the target-stock recovery chain without a native universe scan."""

    retrieved_at = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "snapshot_type": "capital_flow",
        "symbol": symbol,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": {
            "availability": "data_gap",
            "_uzi_fetcher_id": "12_capital_flow",
            "_uzi_raw_result": {
                "ticker": symbol,
                "data": {},
                "fallback": True,
                "source": "scoped_recovery",
                "error": "native universe scan skipped for scoped recovery",
            },
        },
        "quality_status": "data_gap",
        "degraded": True,
        "degrade_reason": "native universe scan skipped for scoped recovery",
        "missing_fields": ["capital_flow"],
        "fallback_applied": True,
        "source": {
            "skill": "uzi_capital_flow_snapshot_skill",
            "vendor": "UZI-Skill",
            "provider_id": "uzi_3_9_2.12_capital_flow",
            "source_id": "scoped_recovery",
            "chain_position": 0,
            "dim": "capital_flow",
            "from_cache": False,
        },
        "source_trace": [
            {
                "source_id": "uzi_3_9_2",
                "provider_id": "uzi_3_9_2.12_capital_flow",
                "status": "skipped",
                "fallback": True,
                "error_type": "ScopedRecovery",
            }
        ],
    }
    recovered = _recover_capital_flow_snapshot(
        snapshot=snapshot,
        query=query,
        symbol=symbol,
        provider_registry=provider_registry,
        as_of_date=as_of_date,
        cutoff_at=cutoff_at,
    )
    checked = _apply_dimension_quality_contract(recovered)
    if as_of_date is not None:
        receipt = checked.get("historical_recovery_receipt")
        if isinstance(receipt, Mapping) and receipt.get("status") == "passed":
            return _annotate_point_in_time_snapshot(
                checked,
                snapshot_type="capital_flow",
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            )
        return _bind_historical_failure(
            checked,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    return checked


_HISTORICAL_RECOVERY_POLICY_VERSION = "pit_recovery_whitelist_v1"
_HISTORICAL_RECOVERY_DATE_KEYS = frozenset(
    {
        "date",
        "trade_date",
        "end_date",
        "ann_date",
        "f_ann_date",
        "publish_date",
        "published_at",
        "report_date",
        "report_period",
        "timestamp",
        "trade_dt",
        "list_date",
        "unlock_date",
        "start_date",
        "latest_lhb_date",
        "latest_historical_lhb_date",
    }
)
_HISTORICAL_UNADJUSTED_DECLARED = frozenset(
    {"", "none", "raw", "unadjusted", "raw_unadjusted"}
)
_HISTORICAL_BOUNDED_MARKET_SOURCES = frozenset({"tushare", "tushare_proxy"})
_HISTORICAL_MARKET_OVERVIEW_KEYS = frozenset(
    {
        "pe_ttm",
        "pe_dynamic",
        "pb",
        "market_cap",
        "market_cap_raw",
        "float_market_cap",
        "circulating_cap_raw",
        "turnover_rate",
        "amplitude",
        "volume",
        "turnover",
        "total_shares",
        "float_shares",
        "free_shares",
        "eps",
        "bps",
        "high_52w",
        "low_52w",
        "ytd_return_pct",
    }
)


def _parse_recovery_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    digits = text[:8]
    if len(digits) == 8 and digits.isdigit():
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _find_future_dated_paths(
    obj: Any,
    as_of_date: date,
    *,
    prefix: str = "",
) -> list[str]:
    violations: list[str] = []
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_text = str(key)
            path = f"{prefix}.{key_text}" if prefix else key_text
            if key_text in _HISTORICAL_RECOVERY_DATE_KEYS and not isinstance(
                value, (Mapping, list, tuple)
            ):
                parsed = _parse_recovery_date(value)
                if parsed is not None and parsed > as_of_date:
                    violations.append(f"{path}={parsed.isoformat()}")
            elif isinstance(value, (Mapping, list, tuple)):
                violations.extend(
                    _find_future_dated_paths(value, as_of_date, prefix=path)
                )
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            if isinstance(item, (Mapping, list, tuple)):
                violations.extend(
                    _find_future_dated_paths(
                        item, as_of_date, prefix=f"{prefix}[{idx}]"
                    )
                )
    return violations


def _build_historical_recovery_receipt(
    *,
    status: str,
    dimension: str,
    as_of_date: date,
    accepted_fields: Sequence[str] = (),
    dropped_fields: Sequence[dict[str, Any]] | None = None,
    rejection_reason: str | None = None,
    provider_id: str | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "policy_version": _HISTORICAL_RECOVERY_POLICY_VERSION,
        "status": status,
        "dimension": dimension,
        "as_of_date": as_of_date.isoformat(),
        "accepted_fields": list(accepted_fields),
        "dropped_fields": [dict(item) for item in (dropped_fields or ())],
    }
    if provider_id:
        receipt["provider_id"] = provider_id
    if rejection_reason:
        receipt["rejection_reason"] = rejection_reason
    return receipt


def _attach_historical_recovery_receipt(
    snapshot: dict[str, Any],
    receipt: Mapping[str, Any],
) -> dict[str, Any]:
    # Must stay top-level (NOT inside facts) so historical_failure_snapshot()
    # preserves its facts-free check on rejected/disabled timeout envelopes.
    updated = dict(snapshot)
    updated["historical_recovery_receipt"] = dict(receipt)
    return updated


def _reject_historical_recovery(
    snapshot: dict[str, Any],
    *,
    dimension: str,
    as_of_date: date,
    rejection_reason: str,
    recovery: Mapping[str, Any] | None = None,
    provider_id: str | None = None,
    dropped_fields: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    traced = (
        _append_recovery_trace(snapshot, dict(recovery))
        if isinstance(recovery, Mapping)
        else dict(snapshot)
    )
    receipt = _build_historical_recovery_receipt(
        status="rejected",
        dimension=dimension,
        as_of_date=as_of_date,
        accepted_fields=[],
        dropped_fields=dropped_fields,
        rejection_reason=rejection_reason,
        provider_id=provider_id,
    )
    return _attach_historical_recovery_receipt(traced, receipt)


def _disable_historical_recovery(
    snapshot: dict[str, Any],
    *,
    dimension: str,
    as_of_date: date,
    reason: str,
) -> dict[str, Any]:
    receipt = _build_historical_recovery_receipt(
        status="disabled_in_historical_mode",
        dimension=dimension,
        as_of_date=as_of_date,
        accepted_fields=[],
        rejection_reason=reason,
    )
    return _attach_historical_recovery_receipt(snapshot, receipt)


def _swap_timeout_raw_result(
    snapshot: dict[str, Any],
    *,
    symbol: str,
    recovered_data: Mapping[str, Any],
    recovery_source: Mapping[str, Any],
    recovery_provider_id: str,
    extra_envelope: Mapping[str, Any] | None = None,
    always_update_source: bool = False,
) -> dict[str, Any]:
    updated = dict(snapshot)
    facts = dict(updated.get("facts") or {})
    original_raw = facts.get("_uzi_raw_result")
    is_timeout_or_empty = isinstance(original_raw, Mapping) and (
        bool(original_raw.get("_timeout"))
        or bool(original_raw.get("error"))
        or not isinstance(original_raw.get("data"), Mapping)
        or not original_raw.get("data")
    )
    if is_timeout_or_empty:
        facts["_uzi_recovery_original_result"] = original_raw
        envelope: dict[str, Any] = {
            "ticker": symbol,
            "data": dict(recovered_data),
            "source": recovery_provider_id,
            "_source": dict(recovery_source),
            "fallback": True,
        }
        if extra_envelope:
            envelope.update(dict(extra_envelope))
        facts["_uzi_raw_result"] = envelope
        updated["facts"] = facts
    if always_update_source or is_timeout_or_empty:
        updated["source"] = dict(recovery_source)
        updated["primary_source"] = dict(recovery_source)
    return updated


def _run_recovery_with_deadline(
    loader: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float = _UZI_RECOVERY_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any] | None, str | None]:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="snapshot-recovery")
    future = submit_budget_context(executor, loader)
    try:
        result = future.result(timeout=timeout_seconds)
        return (
            (dict(result), None)
            if isinstance(result, dict)
            else (None, "InvalidRecoveryPayload")
        )
    except FutureTimeoutError:
        future.cancel()
        return None, "RecoveryTimeout"
    except Exception as exc:  # noqa: BLE001 - External recovery has a separate receipt from its original snapshot.
        record_runtime_failure("snapshots.recover", exc)
        return None, exc.__class__.__name__
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _recover_market_snapshot(
    *,
    snapshot: dict[str, Any],
    query: str,
    symbol: str | None,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    if not symbol:
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason="missing_symbol",
            )
        return snapshot
    registry = provider_registry or _default_provider_registry()
    # The native UZI path already attempted its AkShare/XueQiu chain.  Start
    # recovery at the independent zero-key providers to avoid repeating the
    # same failing transport before reaching eFinance or BaoStock.
    fallback_settings = registry.settings.model_copy(deep=True)
    fallback_settings.provider_policy_overrides["market"] = (
        "efinance_market,baostock_market,direct_http_market,tushare_market"
    )
    fallback_registry = VendorProviderRegistry(
        fallback_settings,
        data_sources=registry.data_sources,
    )
    recovery, error_type = _run_recovery_with_deadline(
        lambda: _BasicMarketSnapshotSkill(fallback_registry).run(
            query=query,
            symbol=symbol,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    )
    if recovery is None:
        failed = _append_recovery_failure(
            snapshot, "market_fallback", error_type or "ProviderError"
        )
        if as_of_date is not None:
            return _reject_historical_recovery(
                failed,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason=error_type or "ProviderError",
            )
        return failed
    recovery_facts = (
        recovery.get("facts") if isinstance(recovery.get("facts"), dict) else {}
    )
    if str(recovery_facts.get("availability") or "").lower() != "available":
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason="recovery_unavailable",
                recovery=recovery,
            )
        return _append_recovery_trace(snapshot, recovery)

    overview = (
        dict(recovery_facts.get("market_overview") or {})
        if isinstance(recovery_facts.get("market_overview"), dict)
        else {}
    )
    history = (
        dict(recovery_facts.get("market_hist") or {})
        if isinstance(recovery_facts.get("market_hist"), dict)
        else {}
    )
    latest_bar = (
        dict(history.get("latest_bar") or {})
        if isinstance(history.get("latest_bar"), dict)
        else {}
    )
    recovery_source = (
        dict(recovery.get("source") or {})
        if isinstance(recovery.get("source"), dict)
        else {}
    )
    recovery_provider_id = str(
        recovery_source.get("provider_id")
        or recovery_source.get("source_id")
        or "market_fallback"
    )
    recovery_source_id = str(recovery_source.get("source_id") or "")

    if as_of_date is not None:
        source_mode = str(
            history.get("source_mode")
            or recovery_facts.get("source_mode")
            or ""
        ).strip()
        if source_mode == "quote_snapshot_fallback":
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason="quote_snapshot_fallback_not_pit_safe",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        future_violations = _find_future_dated_paths(
            {
                "market_hist": history,
                "market_overview": overview,
                "query_window": recovery_facts.get("query_window"),
            },
            as_of_date,
        )
        if future_violations:
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason=f"future_dated_field:{future_violations[0]}",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        adjust_value = history.get("adjust")
        if (
            adjust_value is None
            or str(adjust_value).strip().lower()
            not in _HISTORICAL_UNADJUSTED_DECLARED
        ):
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason="market_hist_not_unadjusted",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        bars = list(history.get("bars") or [])
        for row in bars:
            if not isinstance(row, Mapping):
                return _reject_historical_recovery(
                    snapshot,
                    dimension="0_basic",
                    as_of_date=as_of_date,
                    rejection_reason="invalid_market_hist_bar",
                    recovery=recovery,
                    provider_id=recovery_provider_id,
                )
            bar_day = _parse_recovery_date(row.get("date") or row.get("trade_date"))
            if bar_day is None or bar_day > as_of_date:
                return _reject_historical_recovery(
                    snapshot,
                    dimension="0_basic",
                    as_of_date=as_of_date,
                    rejection_reason="market_hist_bar_date_invalid_or_future",
                    recovery=recovery,
                    provider_id=recovery_provider_id,
                )
        latest_day = _parse_recovery_date(
            latest_bar.get("date") or latest_bar.get("trade_date")
        )
        latest_close = _finite_float(latest_bar.get("close"))
        if (
            latest_day is None
            or latest_day > as_of_date
            or latest_close is None
            or latest_close <= 0
        ):
            return _reject_historical_recovery(
                snapshot,
                dimension="0_basic",
                as_of_date=as_of_date,
                rejection_reason="latest_bar_date_or_close_unproven",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )

        is_pit_bounded_overview = (
            recovery_source_id in {"tushare", "tushare_proxy", "tushare_market"}
            or recovery_provider_id.startswith("tushare")
            or (
                _parse_recovery_date(
                    overview.get("date")
                    or overview.get("trade_date")
                    or overview.get("as_of_date")
                )
                not in {None}
            )
        )
        dropped_fields: list[dict[str, Any]] = []
        sanitized_overview: dict[str, Any] = {
            "latest_bar": dict(latest_bar),
        }
        projected: dict[str, Any] = {
            "code": symbol,
            "name": latest_bar.get("name"),
            "price": latest_close,
            "change_pct": latest_bar.get("pct_change"),
            "open": latest_bar.get("open"),
            "prev_close": latest_bar.get("pre_close"),
            "high": latest_bar.get("high"),
            "low": latest_bar.get("low"),
            "currency": "CNY",
            "market_hist": {
                "adjust": str(adjust_value),
                "bars": bars,
                "latest_bar": dict(latest_bar),
                "start_date": history.get("start_date"),
                "end_date": history.get("end_date"),
            },
        }
        if isinstance(recovery_facts.get("query_window"), dict):
            q_end = _parse_recovery_date(recovery_facts["query_window"].get("end"))
            if q_end == as_of_date:
                projected["query_window"] = dict(recovery_facts["query_window"])
        if is_pit_bounded_overview:
            overview_fields = {
                "name": overview.get("security_name") or latest_bar.get("name"),
                "industry": overview.get("industry"),
                "market_cap_raw": overview.get("market_cap"),
                "circulating_cap_raw": overview.get("float_market_cap"),
                "pb": overview.get("pb"),
                "pe_ttm": overview.get("pe_ttm"),
                "pe_dynamic": overview.get("pe_dynamic"),
            }
            for key, value in overview_fields.items():
                if not _missing_dimension_value(value):
                    projected[key] = value
            for key in (
                "security_name",
                "industry",
                "market_cap",
                "float_market_cap",
                "pb",
                "pe_ttm",
                "pe_dynamic",
            ):
                if not _missing_dimension_value(overview.get(key)):
                    sanitized_overview[key] = overview.get(key)
        else:
            for key in (
                "security_name",
                "industry",
                "market_cap",
                "float_market_cap",
                "pb",
                "pe_ttm",
                "pe_dynamic",
                "latest_price",
                "pct_change",
                "turnover_rate",
            ):
                if not _missing_dimension_value(overview.get(key)):
                    dropped_fields.append(
                        {
                            "field": f"market_overview.{key}",
                            "reason": "undated_live_overview_field_dropped",
                        }
                    )
            if not _missing_dimension_value(latest_bar.get("name")):
                sanitized_overview["security_name"] = latest_bar.get("name")
        projected["market_overview"] = sanitized_overview

        merged = _merge_recovered_fields(
            snapshot,
            recovery=recovery,
            projected=projected,
            partial_reason="uzi_market_historical_pit_recovery_applied",
            force_fields={"code", "price", "market_hist", "market_overview", "currency"},
        )
        raw_data = {
            key: merged["facts"][key]
            for key in (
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
            if key in merged["facts"] and not _missing_dimension_value(merged["facts"][key])
        }
        swapped = _swap_timeout_raw_result(
            merged,
            symbol=symbol,
            recovered_data=raw_data,
            recovery_source=recovery_source,
            recovery_provider_id=recovery_provider_id,
            always_update_source=True,
        )
        accepted = [
            key
            for key, value in projected.items()
            if not _missing_dimension_value(value)
        ]
        receipt = _build_historical_recovery_receipt(
            status="passed",
            dimension="0_basic",
            as_of_date=as_of_date,
            accepted_fields=accepted,
            dropped_fields=dropped_fields,
            provider_id=recovery_provider_id,
        )
        return _attach_historical_recovery_receipt(swapped, receipt)

    projected = {
        "name": overview.get("security_name") or latest_bar.get("name"),
        "price": overview.get("latest_price") or latest_bar.get("close"),
        "change_pct": overview.get("pct_change") or latest_bar.get("pct_change"),
        "industry": overview.get("industry"),
        "market_cap_raw": overview.get("market_cap"),
        "circulating_cap_raw": overview.get("float_market_cap"),
        "pb": overview.get("pb"),
        "pe_dynamic": overview.get("pe_dynamic"),
        "open": (overview.get("spot") or {}).get("今开") or latest_bar.get("open"),
        "prev_close": (overview.get("spot") or {}).get("昨收")
        or latest_bar.get("pre_close"),
        "high": (overview.get("spot") or {}).get("最高") or latest_bar.get("high"),
        "low": (overview.get("spot") or {}).get("最低") or latest_bar.get("low"),
    }
    if not any(not _missing_dimension_value(value) for value in projected.values()):
        return _append_recovery_trace(snapshot, recovery)
    projected["market_overview"] = {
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
    if history:
        projected["market_hist"] = dict(history)
    merged = _merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_market_incomplete_provider_fields_recovered",
        force_fields={"price"},
    )
    if (snapshot.get("facts") or {}).get("_uzi_raw_result", {}).get("_timeout"):
        merged = _swap_timeout_raw_result(
            merged,
            symbol=symbol,
            recovered_data={
                "code": symbol,
                **{
                    k: v
                    for k, v in projected.items()
                    if k != "market_overview" and k != "market_hist" and not _missing_dimension_value(v)
                },
            },
            recovery_source=recovery_source,
            recovery_provider_id=recovery_provider_id,
        )
    return merged


def _recover_kline_snapshot(
    *,
    snapshot: dict[str, Any],
    query: str,
    symbol: str | None,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    """Recover the full unadjusted history hidden by UZI's 60-row view shape."""

    if not symbol:
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason="missing_symbol",
            )
        return snapshot
    registry = provider_registry or _default_provider_registry()
    fallback_settings = registry.settings.model_copy(deep=True)
    fallback_settings.provider_policy_overrides["market"] = (
        "direct_http_market,efinance_market,baostock_market,tushare_market"
    )
    fallback_registry = VendorProviderRegistry(
        fallback_settings,
        data_sources=registry.data_sources,
    )
    if as_of_date is not None:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: KlineSnapshotSkill(provider_registry=fallback_registry).run(
                query=query,
                symbol=symbol,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            )
        )
    else:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: KlineSnapshotSkill(provider_registry=fallback_registry).run(
                query=query,
                symbol=symbol,
            )
        )
    if recovery is None:
        failed = _append_recovery_failure(
            snapshot,
            "kline_history_fallback",
            error_type or "ProviderError",
        )
        if as_of_date is not None:
            return _reject_historical_recovery(
                failed,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason=error_type or "ProviderError",
            )
        return failed
    recovery_facts = (
        recovery.get("facts") if isinstance(recovery.get("facts"), dict) else {}
    )
    recovery_source = (
        dict(recovery.get("source") or {})
        if isinstance(recovery.get("source"), dict)
        else {}
    )
    recovery_provider_id = str(
        recovery_source.get("provider_id")
        or recovery_source.get("source_id")
        or "kline_history_fallback"
    )
    dual_ohlcv = (
        list(recovery_facts.get("ohlcv") or [])
        if isinstance(recovery_facts.get("ohlcv"), list)
        else []
    )
    history = (
        dict(recovery_facts.get("history") or {})
        if isinstance(recovery_facts.get("history"), dict)
        else {}
    )
    history_bars = list(history.get("bars") or [])
    native_bars = dual_ohlcv if len(dual_ohlcv) >= 260 else history_bars

    if as_of_date is not None:
        if str(recovery_facts.get("availability") or "").lower() not in {"available", ""}:
            return _reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason="recovery_unavailable",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        source_mode = str(
            history.get("source_mode")
            or recovery_facts.get("source_mode")
            or ""
        ).strip()
        if source_mode == "quote_snapshot_fallback":
            return _reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason="quote_snapshot_fallback_not_pit_safe",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        if len(native_bars) < 260:
            return _reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason="kline_bars_lt_260",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        future_violations = _find_future_dated_paths(
            {
                "ohlcv": dual_ohlcv,
                "history": history,
                "_unadjusted_ohlcv": recovery_facts.get("_unadjusted_ohlcv"),
                "query_window": recovery_facts.get("query_window"),
            },
            as_of_date,
        )
        if future_violations:
            return _reject_historical_recovery(
                snapshot,
                dimension="2_kline",
                as_of_date=as_of_date,
                rejection_reason=f"future_dated_field:{future_violations[0]}",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        for series_name, series in (
            ("ohlcv", native_bars),
            ("_unadjusted_ohlcv", list(recovery_facts.get("_unadjusted_ohlcv") or [])),
        ):
            for row in series:
                if not isinstance(row, Mapping):
                    return _reject_historical_recovery(
                        snapshot,
                        dimension="2_kline",
                        as_of_date=as_of_date,
                        rejection_reason=f"invalid_{series_name}_bar",
                        recovery=recovery,
                        provider_id=recovery_provider_id,
                    )
                bar_day = _parse_recovery_date(
                    row.get("date") or row.get("trade_date")
                )
                if bar_day is None or bar_day > as_of_date:
                    return _reject_historical_recovery(
                        snapshot,
                        dimension="2_kline",
                        as_of_date=as_of_date,
                        rejection_reason=f"{series_name}_bar_date_invalid_or_future",
                        recovery=recovery,
                        provider_id=recovery_provider_id,
                    )

        authentic_unadjusted: list[dict[str, Any]] = []
        if dual_ohlcv and len(dual_ohlcv) >= 260:
            declared_adj = str(recovery_facts.get("ohlcv_adjustment") or "qfq").strip().lower()
            projected_kline: dict[str, Any] = {
                "ohlcv": dual_ohlcv,
                "kline_daily": deepcopy(dual_ohlcv),
                "ohlcv_adjustment": declared_adj or "qfq",
            }
            raw_unadjusted = recovery_facts.get("_unadjusted_ohlcv")
            if isinstance(raw_unadjusted, list) and len(raw_unadjusted) >= 260:
                authentic_unadjusted = [dict(row) for row in raw_unadjusted if isinstance(row, Mapping)]
            elif declared_adj in {"none", "unadjusted", "raw_unadjusted", ""}:
                authentic_unadjusted = [dict(row) for row in dual_ohlcv if isinstance(row, Mapping)]
            indicator_source = (
                dict((recovery_facts.get("_uzi_raw_result") or {}).get("data") or {})
                if isinstance(recovery_facts.get("_uzi_raw_result"), dict)
                else {}
            )
            for field in (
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
            ):
                value = recovery_facts.get(field)
                if value is None:
                    value = indicator_source.get(field)
                if not _missing_dimension_value(value):
                    projected_kline[field] = value
            from research_system.adapters.vendors.uzi_kline_projection import native_kline_data

            derived_kline = {
                **_point_in_time_kline_indicators(dual_ohlcv),
                **native_kline_data(dual_ohlcv),
            }
            for field, derived_val in derived_kline.items():
                if _missing_dimension_value(projected_kline.get(field)) and not _missing_dimension_value(derived_val):
                    projected_kline[field] = derived_val
        else:
            from research_system.adapters.vendors.uzi_kline_projection import native_kline_data

            adj = _declared_ohlcv_adjustment(history) or "none"
            projected_kline = {
                **_point_in_time_kline_indicators(history_bars),
                **native_kline_data(history_bars),
                "ohlcv": history_bars,
                "kline_daily": deepcopy(history_bars),
                "history": history,
                "ohlcv_adjustment": adj,
            }
            if adj in {"none", ""}:
                authentic_unadjusted = [dict(row) for row in history_bars if isinstance(row, Mapping)]

        if isinstance(recovery_facts.get("query_window"), dict):
            q_end = _parse_recovery_date(recovery_facts["query_window"].get("end"))
            if q_end == as_of_date:
                projected_kline["query_window"] = dict(recovery_facts["query_window"])

        merged = _merge_recovered_fields(
            snapshot,
            recovery=recovery,
            projected=projected_kline,
            partial_reason="uzi_kline_historical_pit_recovery_applied",
            force_fields={"ohlcv", "kline_daily", "ohlcv_adjustment"},
        )
        if authentic_unadjusted:
            merged["facts"]["_unadjusted_ohlcv"] = authentic_unadjusted
        extra_env = (
            {"_unadjusted_ohlcv": authentic_unadjusted}
            if authentic_unadjusted
            else None
        )
        swapped = _swap_timeout_raw_result(
            merged,
            symbol=symbol,
            recovered_data={
                key: merged["facts"][key]
                for key in projected_kline
                if key not in {"history", "query_window"}
                and key in merged["facts"]
            },
            recovery_source=recovery_source,
            recovery_provider_id=recovery_provider_id,
            extra_envelope=extra_env,
            always_update_source=True,
        )
        accepted = list(projected_kline.keys())
        if authentic_unadjusted:
            accepted.append("_unadjusted_ohlcv")
        receipt = _build_historical_recovery_receipt(
            status="passed",
            dimension="2_kline",
            as_of_date=as_of_date,
            accepted_fields=accepted,
            provider_id=recovery_provider_id,
        )
        return _attach_historical_recovery_receipt(swapped, receipt)

    if len(history_bars) < 260 and len(dual_ohlcv) < 260:
        return _append_recovery_trace(snapshot, recovery)
    if len(dual_ohlcv) >= 260:
        projected_live: dict[str, Any] = {
            "ohlcv": dual_ohlcv,
            "ohlcv_adjustment": str(recovery_facts.get("ohlcv_adjustment") or "qfq"),
        }
    else:
        projected_live = {
            "ohlcv": history_bars,
            "history": history,
            "ohlcv_adjustment": _declared_ohlcv_adjustment(history),
        }
    merged_live = _merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected_live,
        partial_reason="uzi_kline_display_window_recovered_as_full_unadjusted_history",
        force_fields={"ohlcv", "history", "ohlcv_adjustment"},
    )
    if (snapshot.get("facts") or {}).get("_uzi_raw_result", {}).get("_timeout"):
        merged_live = _swap_timeout_raw_result(
            merged_live,
            symbol=symbol,
            recovered_data=projected_live,
            recovery_source=recovery_source,
            recovery_provider_id=recovery_provider_id,
        )
    return merged_live


def _recover_valuation_snapshot(
    *,
    snapshot: dict[str, Any],
    dependencies: dict[str, dict[str, Any]] | None,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    basic_result = (dependencies or {}).get("0_basic") or {}
    basic = (
        basic_result.get("data") if isinstance(basic_result.get("data"), dict) else {}
    )
    if not basic:
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="10_valuation",
                as_of_date=as_of_date,
                rejection_reason="dependency_0_basic_missing",
            )
        return snapshot
    if as_of_date is not None:
        if (
            basic_result.get("error")
            or basic_result.get("_timeout")
            or not _positive_dimension_value(basic.get("price"))
            or _find_future_dated_paths(basic_result, as_of_date)
        ):
            return _reject_historical_recovery(
                snapshot,
                dimension="10_valuation",
                as_of_date=as_of_date,
                rejection_reason="dependency_0_basic_unverified_or_future_dated",
            )
    pe = basic.get("pe_ttm")
    pe_basis = "ttm"
    if _missing_dimension_value(pe):
        pe = basic.get("pe_dynamic")
        pe_basis = "dynamic"
    projected = {
        "pe": str(pe) if not _missing_dimension_value(pe) else None,
        "pb": str(basic.get("pb"))
        if not _missing_dimension_value(basic.get("pb"))
        else None,
        "current_price": basic.get("price"),
        "market_cap_raw": basic.get("market_cap_raw"),
        "industry": basic.get("industry"),
        "pe_basis": pe_basis if not _missing_dimension_value(pe) else None,
    }
    if not any(not _missing_dimension_value(value) for value in projected.values()):
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="10_valuation",
                as_of_date=as_of_date,
                rejection_reason="dependency_0_basic_no_valuation_fields",
            )
        return snapshot
    if as_of_date is not None and _missing_dimension_value(projected["pe"]) and _missing_dimension_value(projected["pb"]):
        return _reject_historical_recovery(
            snapshot,
            dimension="10_valuation",
            as_of_date=as_of_date,
            rejection_reason="dependency_0_basic_missing_pe_and_pb",
        )
    dependency_source = {
        "skill": "uzi_dependency_recovery",
        "vendor": "Agent OS",
        "provider_id": "dependency.0_basic",
        "source_id": str(basic_result.get("source") or "0_basic"),
        "chain_position": 1,
        "dim": "valuation",
        "from_cache": False,
    }
    recovery = {
        "source": dependency_source,
        "source_trace": [
            {
                "provider_id": "dependency.0_basic",
                "source_id": dependency_source["source_id"],
                "status": "available",
            }
        ],
    }
    merged = _merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_valuation_unavailable_current_fields_recovered_from_0_basic",
        force_fields={"pe", "pb"},
    )
    if as_of_date is not None:
        swapped = _swap_timeout_raw_result(
            merged,
            symbol=str(snapshot.get("symbol") or ""),
            recovered_data={
                key: value
                for key, value in projected.items()
                if not _missing_dimension_value(value)
            },
            recovery_source=dependency_source,
            recovery_provider_id="dependency.0_basic",
            extra_envelope={"_valuation_source_policy": "0_basic_dependency"},
            always_update_source=True,
        )
        accepted = [
            key for key, value in projected.items() if not _missing_dimension_value(value)
        ]
        receipt = _build_historical_recovery_receipt(
            status="passed",
            dimension="10_valuation",
            as_of_date=as_of_date,
            accepted_fields=accepted,
            provider_id="dependency.0_basic",
        )
        return _attach_historical_recovery_receipt(swapped, receipt)
    return merged


def _recover_lhb_snapshot(
    *,
    snapshot: dict[str, Any],
    query: str,
    symbol: str | None,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    if not symbol:
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason="missing_symbol",
            )
        return snapshot
    registry = provider_registry or _default_provider_registry()
    if as_of_date is not None:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: LHBSnapshotSkill(registry).run(
                query=query,
                symbol=symbol,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            )
        )
    else:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: LHBSnapshotSkill(registry).run(query=query, symbol=symbol)
        )
    if recovery is None:
        failed = _append_recovery_failure(
            snapshot, "lhb_fallback", error_type or "ProviderError"
        )
        if as_of_date is not None:
            return _reject_historical_recovery(
                failed,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason=error_type or "ProviderError",
            )
        return failed
    recovery_facts = (
        recovery.get("facts") if isinstance(recovery.get("facts"), dict) else {}
    )
    recovery_source = (
        dict(recovery.get("source") or {})
        if isinstance(recovery.get("source"), dict)
        else {}
    )
    recovery_provider_id = str(
        recovery_source.get("provider_id")
        or recovery_source.get("source_id")
        or "lhb_fallback"
    )
    if str(recovery_facts.get("availability") or "").lower() != "available":
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason="recovery_unavailable",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        return _append_recovery_trace(snapshot, recovery)
    detail_records = [
        dict(row)
        for row in [
            *list(recovery_facts.get("buy_detail") or []),
            *list(recovery_facts.get("sell_detail") or []),
        ]
        if isinstance(row, dict)
    ]
    statistic_records = [
        dict(row)
        for row in list(recovery_facts.get("lhb_statistics") or [])
        if isinstance(row, dict)
    ]
    if as_of_date is not None:
        if statistic_records:
            return _reject_historical_recovery(
                snapshot,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason="lhb_statistics_live_only",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        future_violations = _find_future_dated_paths(recovery_facts, as_of_date)
        if future_violations:
            return _reject_historical_recovery(
                snapshot,
                dimension="16_lhb",
                as_of_date=as_of_date,
                rejection_reason=f"future_dated_field:{future_violations[0]}",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
    # Preserve both lists in full; stock-level totals cannot replace seat records.
    records = recovery_facts.get("lhb_records", detail_records)
    projected = {
        "lhb_count_30d": recovery_facts.get("lhb_count_30d"),
        "lhb_records": records,
        "lhb_statistics": [] if as_of_date is not None else statistic_records,
        "latest_lhb_date": recovery_facts.get("latest_lhb_date"),
        "latest_historical_lhb_date": recovery_facts.get("latest_historical_lhb_date"),
        "matched_youzi": recovery_facts.get("matched_youzi") or [],
        "matched_youzi_detail": recovery_facts.get("matched_youzi_detail") or {},
        "matched_youzi_query_status": recovery_facts.get("matched_youzi_query_status"),
        "inst_vs_youzi": recovery_facts.get("inst_vs_youzi"),
        "unclassified_funds": recovery_facts.get("unclassified_funds"),
        "lhb_unique_seat_count": recovery_facts.get("lhb_unique_seat_count"),
        "lhb_count_basis": recovery_facts.get("lhb_count_basis"),
        "buy_top_total": recovery_facts.get("buy_top_total"),
        "sell_top_total": recovery_facts.get("sell_top_total"),
        "browser_evidence": recovery_facts.get("browser_evidence") or {},
        "observation_status": recovery_facts.get("observation_status"),
        "observation_window_days": recovery_facts.get("observation_window_days"),
        "lhb_query_coverage": recovery_facts.get("lhb_query_coverage"),
    }
    from research_system.market_data.native_field_contracts import native_allowed_empty_fields

    merged = _merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_lhb_empty_provider_chain_recovery_applied",
        force_fields=(
            {"lhb_count_30d"}
            if recovery_facts.get("observation_status") == "verified_non_empty"
            else set()
        ),
        allowed_empty_fields=set(native_allowed_empty_fields("16_lhb", {"raw": recovery_facts})),
    )
    if as_of_date is not None:
        swapped = _swap_timeout_raw_result(
            merged,
            symbol=symbol,
            recovered_data={
                key: merged["facts"][key]
                for key in projected
                if key in merged["facts"]
            },
            recovery_source=recovery_source,
            recovery_provider_id=recovery_provider_id,
            always_update_source=True,
        )
        accepted = [
            key
            for key, value in projected.items()
            if not _missing_dimension_value(value) or key == "lhb_count_30d"
        ]
        receipt = _build_historical_recovery_receipt(
            status="passed",
            dimension="16_lhb",
            as_of_date=as_of_date,
            accepted_fields=accepted,
            provider_id=recovery_provider_id,
        )
        return _attach_historical_recovery_receipt(swapped, receipt)
    return merged


def _recover_governance_snapshot(
    *,
    snapshot: dict[str, Any],
    query: str,
    symbol: str | None,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    del cutoff_at
    if as_of_date is not None:
        # Governance fallback relies on live-only pledge/insider/overview
        # tables without point-in-time cutoffs; fail closed in historical mode.
        return _disable_historical_recovery(
            snapshot,
            dimension="11_governance",
            as_of_date=as_of_date,
            reason="live_only_governance_tables_not_pit_safe",
        )
    if not symbol:
        return snapshot
    registry = provider_registry or _default_provider_registry()
    recovery, error_type = _run_recovery_with_deadline(
        lambda: GovernanceSnapshotSkill(provider_registry=registry).run(
            query=query,
            symbol=symbol,
        )
    )
    if recovery is None:
        return _append_recovery_failure(
            snapshot,
            "governance_fallback",
            error_type or "ProviderError",
        )
    recovery_facts = (
        recovery.get("facts") if isinstance(recovery.get("facts"), dict) else {}
    )
    projected = {
        "company_pledge_statistics": recovery_facts.get("company_pledge_statistics") or [],
        "insider_trades_1y": recovery_facts.get("insider_trades_1y") or [],
        "observation_status": recovery_facts.get("observation_status"),
        "source_coverage": recovery_facts.get("source_coverage") or {},
        "governance_evidence": recovery_facts.get("governance_evidence") or [],
        "browser_evidence": recovery_facts.get("browser_evidence") or {},
        "company_info": recovery_facts.get("info") or {},
        "banking_metrics": recovery_facts.get("banking_metrics") or {},
    }
    from research_system.adapters.vendors.controller_pledge import sanitize_governance_pledge

    # Older provider/cache payloads may still expose the pre-policy alias.
    # Classify it before recovery so it cannot mix with a derived observation.
    classified = sanitize_governance_pledge(recovery_facts)
    for field in ("pledge", "actual_controller", "controller", "controller_pledge_coverage",
                  "company_pledge_statistics", "pledge_observations"):
        if field in classified:
            projected[field] = classified[field]
    controller_fields = {"pledge", "pledges", "actual_controller", "controller", "controller_pledge_coverage"}
    current_facts = sanitize_governance_pledge(dict(snapshot.get("facts") or {}))
    envelope = _uzi_raw_result(snapshot) or {}
    current_native = sanitize_governance_pledge(
        dict(envelope["data"]) if isinstance(envelope.get("data"), dict) else {}
    )
    if current_native.get("pledge") or current_facts.get("pledge") or not classified.get("pledge"):
        # A lower source cannot replace a complete controller observation, nor
        # merge its missing-coverage diagnostics into a higher source's ratio.
        projected = {key: value for key, value in projected.items() if key not in controller_fields}
    else:
        # Select recovery's full identity/ratio/coverage group before the
        # generic missing-field merge. Otherwise its valid pledge could retain
        # the previous source's nonempty "missing" status or controller name.
        facts = {key: value for key, value in (snapshot.get("facts") or {}).items()
                 if key not in controller_fields}
        snapshot = {**snapshot, "facts": facts}
    if not any(not _missing_dimension_value(value) for value in projected.values()):
        return _append_recovery_trace(snapshot, recovery)
    return _merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_governance_empty_public_evidence_recovery_applied",
    )


def _recover_capital_flow_snapshot(
    *,
    snapshot: dict[str, Any],
    query: str,
    symbol: str | None,
    provider_registry: VendorProviderRegistry | None,
    as_of_date: date | None = None,
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    """Recover target-stock capital observations without replacing the pinned UZI fetcher.

    UZI remains the primary collector for the broad capital-flow dimension.
    When its individual-flow endpoint is empty or the native fetcher times out,
    the ordinary provider chain fills target-stock observations and their provenance. The
    untouched UZI result remains in ``_uzi_raw_result`` for parity and replay.
    """

    if not symbol:
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason="missing_symbol",
            )
        return snapshot
    registry = provider_registry or _default_provider_registry()
    # Keep the legacy fallback tail; registry policy prepends configured proxy
    # and official TuShare sources. The skill bounds the entire chain so a slow
    # lower source cannot discard already acquired preferred observations.
    fallback_settings = registry.settings.model_copy(deep=True)
    fallback_settings.provider_policy_overrides["capital_flow"] = (
        "akshare_margin,efinance_capital_flow,tushare_capital_flow"
    )
    fallback_registry = VendorProviderRegistry(
        fallback_settings,
        data_sources=registry.data_sources,
    )
    if as_of_date is not None:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: CapitalFlowSnapshotSkill(provider_registry=fallback_registry).run(
                query=query,
                symbol=symbol,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
            ),
            timeout_seconds=_uzi_per_fetcher_timeout_seconds("capital_flow"),
        )
    else:
        recovery, error_type = _run_recovery_with_deadline(
            lambda: CapitalFlowSnapshotSkill(provider_registry=fallback_registry).run(
                query=query,
                symbol=symbol,
            ),
            timeout_seconds=_uzi_per_fetcher_timeout_seconds("capital_flow"),
        )
    if recovery is None:
        failed = _append_recovery_failure(
            snapshot,
            "capital_flow_fallback",
            error_type or "ProviderError",
        )
        if as_of_date is not None:
            return _reject_historical_recovery(
                failed,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason=error_type or "ProviderError",
            )
        return failed
    recovery_facts = (
        recovery.get("facts") if isinstance(recovery.get("facts"), dict) else {}
    )
    recovery_source = dict(recovery.get("source") or {})
    recovery_provider_id = str(
        recovery_source.get("provider_id")
        or recovery_source.get("source_id")
        or "capital_flow_fallback"
    )
    if str(recovery_facts.get("availability") or "").lower() != "available":
        if as_of_date is not None:
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason="recovery_unavailable",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        failed = dict(snapshot)
        failed["source_trace"] = [
            *list(snapshot.get("source_trace") or []),
            *list(recovery.get("source_trace") or []),
        ]
        return failed

    recovered_fields = (
        "symbol",
        "normalized_symbol",
        "latest_flow",
        "recent_flows",
        "main_fund_flow_20d",
        "main_20d",
        "main_5d",
        "main_flow_coverage",
        "main_flow_rank",
        "main_flow_rank_status",
        "money_flow",
        "northbound",
        "margin",
        "margin_recent",
        "margin_trend",
        "margin_trend_details",
        "margin_coverage",
        "holder_count_history",
        "holder_count_quarterly",
        "holder_count_coverage",
        "shareholder_counts",
        "holders_trend",
        "holders_trend_basis",
        "institutional_history",
        "institutional_fund_holdings",
        "capital_flow_coverage",
        "query_window",
        "northbound_top10",
        "northbound_custody_holdings",
        "top10_float_holders",
        "block_trades_recent",
        "unlock_recent",
        "unlock_announced_schedule",
    )
    if as_of_date is not None:
        if str(recovery_facts.get("source_mode") or "") == "quote_snapshot_fallback":
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason="quote_snapshot_fallback_not_pit_safe",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        future_violations = _find_future_dated_paths(recovery_facts, as_of_date)
        if future_violations:
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason=f"future_dated_field:{future_violations[0]}",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        q_window = recovery_facts.get("query_window")
        if not isinstance(q_window, Mapping):
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason="missing_historical_query_window",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
        q_end = _parse_recovery_date(q_window.get("end"))
        if q_end is None or q_end > as_of_date:
            return _reject_historical_recovery(
                snapshot,
                dimension="12_capital_flow",
                as_of_date=as_of_date,
                rejection_reason="query_window_end_invalid_or_future",
                recovery=recovery,
                provider_id=recovery_provider_id,
            )
    facts = dict(snapshot.get("facts") or {})
    accepted_fields: list[str] = []
    for field in recovered_fields:
        if field in recovery_facts:
            facts[field] = recovery_facts[field]
            if not _missing_dimension_value(recovery_facts[field]):
                accepted_fields.append(field)
    facts["availability"] = "available"

    raw_result = facts.get("_uzi_raw_result")
    raw_data = raw_result.get("data") if isinstance(raw_result, dict) else None
    uzi_has_other_data = bool(raw_data) if isinstance(raw_data, dict) else False
    if not uzi_has_other_data:
        # The scoped route starts with a deliberate empty/skipped envelope.
        # Keep it for audit, but validate and persist the successful recovery
        # as the effective observation instead of inheriting its error flag.
        facts["_uzi_recovery_original_result"] = raw_result
        facts["_uzi_raw_result"] = {
            "ticker": symbol,
            "data": {key: recovery_facts[key] for key in recovered_fields if key in recovery_facts},
            "source": recovery_provider_id, "_source": recovery_source, "fallback": True,
        }

    recovered = dict(snapshot)
    recovered.update(
        {
            "facts": facts,
            **({"source": recovery_source, "primary_source": recovery_source} if not uzi_has_other_data else {}),
            "quality_status": "available" if uzi_has_other_data else "degraded",
            "degraded": not uzi_has_other_data,
            "degrade_reason": None
            if uzi_has_other_data
            else "uzi_capital_flow_observations_recovered",
            "missing_fields": []
            if uzi_has_other_data
            else ["capital_flow.uzi_extended_fields"],
            "fallback_applied": True,
            "fallback_sources": [recovery_source] if recovery_source else [],
            "field_sources": {
                **dict(snapshot.get("field_sources") or {}),
                **{
                    field: (recovery.get("field_sources") or {}).get(field, recovery_provider_id)
                    for field in recovered_fields if field in recovery_facts
                },
                **{path: source for path, source in (recovery.get("field_sources") or {}).items()
                   if path.split(".")[0] in recovered_fields},
            },
            "source_trace": [
                *list(snapshot.get("source_trace") or []),
                *list(recovery.get("source_trace") or []),
            ],
        }
    )
    if as_of_date is not None:
        receipt = _build_historical_recovery_receipt(
            status="passed",
            dimension="12_capital_flow",
            as_of_date=as_of_date,
            accepted_fields=accepted_fields,
            provider_id=recovery_provider_id,
        )
        return _attach_historical_recovery_receipt(recovered, receipt)
    return recovered


def _missing_dimension_value(value: Any) -> bool:
    """Return whether a provider value carries no usable observation.

    Zero is deliberately not treated as missing here: a verified zero can be
    a valid percentage, balance or event count.  Callers that require a
    positive metric (for example price or PE) apply that rule separately.
    """

    if value is None:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        return normalized in {
            "",
            "-",
            "--",
            "—",
            "n/a",
            "na",
            "none",
            "null",
            "nan",
            "暂无",
            "暂无数据",
            "无数据",
        }
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return not value
    return False


def _positive_dimension_value(value: Any) -> bool:
    if _missing_dimension_value(value) or isinstance(value, bool):
        return False
    try:
        return float(str(value).replace(",", "")) > 0
    except (TypeError, ValueError):
        # Market-cap strings such as ``1.82万亿`` still represent a real
        # provider observation even though they are not plain floats.
        return bool(str(value).strip())


def _valuation_has_core(data: dict[str, Any]) -> bool:
    return any(
        _positive_dimension_value(data.get(field))
        for field in ("pe", "pe_ttm", "pe_dynamic", "pb")
    )


def _append_recovery_failure(
    snapshot: dict[str, Any],
    provider_id: str,
    error_type: str,
) -> dict[str, Any]:
    failed = dict(snapshot)
    failed["source_trace"] = [
        *list(snapshot.get("source_trace") or []),
        {
            "provider_id": provider_id,
            "source_id": provider_id,
            "status": "provider_unavailable",
            "fallback": True,
            "error_type": str(error_type or "ProviderError"),
        },
    ]
    return failed


def _append_recovery_trace(
    snapshot: dict[str, Any],
    recovery: dict[str, Any],
) -> dict[str, Any]:
    traced = dict(snapshot)
    recovery_trace = list(recovery.get("source_trace") or [])
    if not recovery_trace and isinstance(recovery.get("source"), dict):
        source = dict(recovery["source"])
        recovery_trace = [
            {
                "provider_id": source.get("provider_id"),
                "source_id": source.get("source_id"),
                "status": str(
                    (recovery.get("facts") or {}).get("availability") or "data_gap"
                ),
                "fallback": True,
            }
        ]
    traced["source_trace"] = [
        *list(snapshot.get("source_trace") or []),
        *recovery_trace,
    ]
    return traced


def _merge_missing_values(current: Any, incoming: Any) -> tuple[Any, bool]:
    """Recursively fill only absent values and report whether anything changed."""

    if isinstance(current, dict) and isinstance(incoming, dict):
        merged = dict(current)
        changed = False
        for key, value in incoming.items():
            if key in merged:
                merged_value, field_changed = _merge_missing_values(merged[key], value)
                if field_changed:
                    merged[key] = merged_value
                    changed = True
            elif not _missing_dimension_value(value):
                merged[key] = value
                changed = True
        return merged, changed
    if _missing_dimension_value(current) and not _missing_dimension_value(incoming):
        return incoming, True
    return current, False


def _merge_recovered_fields(
    snapshot: dict[str, Any],
    *,
    recovery: dict[str, Any],
    projected: dict[str, Any],
    partial_reason: str,
    force_fields: set[str] | None = None,
    allowed_empty_fields: set[str] | None = None,
) -> dict[str, Any]:
    facts = dict(snapshot.get("facts") or {})
    changed_fields: list[str] = []
    forced = force_fields or set()
    for field, value in projected.items():
        current = facts.get(field)
        if field in (allowed_empty_fields or ()) and (field not in facts or current != value):
            merged, changed = value, True
        elif field in forced and not _missing_dimension_value(value) and current != value:
            merged, changed = value, True
        else:
            merged, changed = _merge_missing_values(current, value)
        if changed:
            facts[field] = merged
            changed_fields.append(field)
    if not changed_fields:
        return _append_recovery_trace(snapshot, recovery)

    facts["availability"] = "available"
    facts["_recovery_reason"] = partial_reason
    recovery_source = (
        dict(recovery.get("source") or {})
        if isinstance(recovery.get("source"), dict)
        else {}
    )
    recovery_provider_id = str(
        recovery_source.get("provider_id")
        or recovery_source.get("source_id")
        or "provider_recovery"
    )
    fallback_sources = [
        *list(snapshot.get("fallback_sources") or []),
        *([recovery_source] if recovery_source else []),
    ]
    merged_snapshot = dict(snapshot)
    merged_snapshot.update(
        {
            "facts": facts,
            "quality_status": "available",
            "degraded": False,
            "degrade_reason": None,
            "fallback_applied": True,
            "fallback_sources": fallback_sources,
            "field_sources": {
                **dict(snapshot.get("field_sources") or {}),
                **{field: recovery_provider_id for field in changed_fields},
            },
            "source_trace": [
                *list(snapshot.get("source_trace") or []),
                *list(recovery.get("source_trace") or []),
            ],
        }
    )
    return merged_snapshot


def _dimension_observations(snapshot: dict[str, Any]) -> dict[str, Any]:
    from research_system.market_data.native_field_contracts import native_empty_value

    raw = _uzi_raw_result(snapshot) or {}
    observations = (
        dict(raw.get("data") or {}) if isinstance(raw.get("data"), dict) else {}
    )
    facts = snapshot.get("facts") if isinstance(snapshot.get("facts"), dict) else {}
    for field, value in facts.items():
        if field.startswith("_") or field in {"availability", "data_gap", "message"}:
            continue
        if field not in observations or native_empty_value(observations[field]):
            observations[field] = value
    return observations


def _peer_observation_count(data: dict[str, Any]) -> int:
    rows = data.get("peer_table") or data.get("peer_comparison") or []
    if isinstance(rows, list):
        non_self = [
            row for row in rows if not isinstance(row, dict) or not row.get("is_self")
        ]
        # Some upstream tables omit is_self.  A table with at least two rows
        # necessarily contains a comparison even when it cannot label self.
        local_count = (
            len(non_self)
            if any(isinstance(row, dict) and row.get("is_self") for row in rows)
            else max(0, len(rows) - 1)
        )
    else:
        local_count = 0
    global_comparison = data.get("global_peer_comparison")
    global_count = (
        int(global_comparison.get("peer_count") or 0)
        if isinstance(global_comparison, dict)
        else 0
    )
    return max(local_count, global_count)


def _apply_dimension_quality_contract(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Use the pinned UZI field rules without extra host business requirements."""
    from research_system.market_data.native_field_contracts import native_field_quality

    snapshot_type = str(snapshot.get("snapshot_type") or "")
    dimension = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    if dimension is None:
        return dict(snapshot)
    if dimension == "11_governance":
        from research_system.adapters.vendors.controller_pledge import sanitize_governance_pledge

        # Recovery and cached/native inputs can reach this boundary after the
        # preferred source chain. Keep their company totals as supplementary
        # observations rather than filling the controller-specific field.
        facts = sanitize_governance_pledge(dict(snapshot.get("facts") or {}))
        envelope = facts.get("_uzi_raw_result")
        if isinstance(envelope, dict) and isinstance(envelope.get("data"), dict):
            envelope_data = sanitize_governance_pledge(envelope["data"])
            controller_fields = {"pledge", "pledges", "actual_controller", "controller", "controller_pledge_coverage"}
            if envelope_data.get("pledge"):
                for field in controller_fields:
                    facts.pop(field, None)
            elif facts.get("pledge"):
                for field in controller_fields:
                    envelope_data.pop(field, None)
            facts["_uzi_raw_result"] = {
                **envelope, "data": envelope_data,
            }
        snapshot = {**snapshot, "facts": facts}
    data = _dimension_observations(snapshot)
    contract = native_field_quality(dimension, {"raw": data})
    native_envelope = _uzi_raw_result(snapshot)
    envelope = native_envelope or {}
    pipeline = envelope.get("_pipeline")
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    error = str(envelope.get("error") or (
        pipeline.get("error") if pipeline.get("quality") in {None, "", "error"} else ""
    ) or "").strip()
    source_error = bool(error or envelope.get("_timeout") or pipeline.get("quality") == "error")
    if native_envelope is None and "uzi_pipeline_error" in (snapshot.get("degrade_reasons") or []):
        source_error = True
    declared = str(snapshot.get("quality_status") or snapshot.get("status") or "").lower()
    transport_failure = declared in {
        "error", "failed", "provider_unavailable", "rate_limited", "parse_failed", "timeout",
    }
    facts = dict(snapshot.get("facts") or {})
    historical_disclosure = (
        facts.get("availability") == "historically_unavailable"
        or facts.get("excluded_from_scoring") is True
    )
    if source_error or transport_failure or historical_disclosure:
        quality = declared if transport_failure else "data_gap"
        native_quality = "error" if source_error or transport_failure else contract["quality"]
        gaps = list(pipeline.get("data_gaps") or []) if source_error else list(contract["data_gaps"])
        reasons = list(snapshot.get("degrade_reasons") or [])
        if source_error:
            reasons = list(dict.fromkeys([*reasons, "uzi_pipeline_error"]))
        reason = error or snapshot.get("degrade_reason") or native_quality
    else:
        native_quality = contract["quality"]
        quality = {"full": "available", "partial": "degraded", "missing": "data_gap"}[native_quality]
        gaps = list(contract["data_gaps"])
        reasons = [] if native_quality == "full" else [f"uzi_pipeline_{native_quality}"]
        reason = reasons[0] if reasons else None
    # Existing provider diagnostic codes remain in their original fact/source
    # envelope. Only declared native fields populate the business gap list.
    if not historical_disclosure:
        facts["availability"] = quality
    checked = dict(snapshot)
    checked.update(
        facts=facts,
        quality_status=quality,
        native_quality_status=native_quality,
        native_field_contract=contract,
        degraded=quality != "available",
        missing_fields=gaps,
        degrade_reason=reason,
        degrade_reasons=reasons,
    )
    return checked


def _fetcher_failure_snapshot(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    exc: Exception,
    symbol_route_failed: bool = False,
) -> dict[str, Any]:
    """Represent one native fetcher crash without aborting sibling fetchers."""

    fetcher_id = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    status = classify_provider_exception(exc)
    # Provider boundaries expose the exception type and stable taxonomy only;
    # raw transport text may contain credentials or private upstream details.
    reason = f"{exc.__class__.__name__}: {status}"
    raw_result = {
        "ticker": symbol,
        "data": {},
        "fallback": True,
        "error": reason,
        "source": "lib.pipeline.collect"
        if symbol_route_failed
        else fetcher_id or snapshot_type,
    }
    facts = {
        **failure_facts(status),
        "availability": "data_gap",
        "_uzi_raw_result": raw_result,
    }
    if fetcher_id and not symbol_route_failed:
        facts["_uzi_fetcher_id"] = fetcher_id
    if symbol_route_failed:
        # Pinned versus/portfolio skip a symbol whose pipeline orchestration
        # failed (unless a complete report cache is available). Prevent host
        # recovery from rebuilding it dimension by dimension.
        facts["_uzi_symbol_route_failed"] = True
    retrieved_at = datetime.now(timezone.utc).isoformat()
    provider_id = (
        "uzi_3_9_2.root_collection"
        if symbol_route_failed
        else f"uzi_3_9_2.{fetcher_id}"
        if fetcher_id
        else snapshot_type
    )
    source_id = (
        "root_symbol_route" if symbol_route_failed else fetcher_id or snapshot_type
    )
    return {
        "snapshot_type": snapshot_type,
        "symbol": symbol,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": "data_gap",
        "degraded": True,
        "degrade_reason": reason,
        "missing_fields": [snapshot_type],
        "fallback_applied": True,
        "source": {
            "skill": "uzi_root_collection"
            if symbol_route_failed
            else f"uzi_{snapshot_type}_snapshot_skill",
            "vendor": "UZI-Skill" if fetcher_id else "finance_ashare",
            "provider_id": provider_id,
            "source_id": source_id,
            "chain_position": 0,
            "dim": snapshot_type,
            "from_cache": False,
        },
        "source_trace": [
            {
                "source_id": source_id,
                "provider_id": provider_id,
                "status": status,
                "fallback": True,
                "error_type": exc.__class__.__name__,
            }
        ],
    }


def _uzi_raw_result(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    facts = snapshot.get("facts") if isinstance(snapshot.get("facts"), dict) else {}
    result = facts.get("_uzi_raw_result")
    return dict(result) if isinstance(result, dict) else None


def _instantiate_skill(skill_cls, provider_registry: VendorProviderRegistry | None):
    if (
        provider_registry is not None
        and "provider_registry" in inspect.signature(skill_cls).parameters
    ):
        return skill_cls(provider_registry=provider_registry)
    return skill_cls()


def _default_provider_registry() -> VendorProviderRegistry:
    repository_root = Path(__file__).resolve().parents[3]
    return VendorProviderRegistry(Settings.from_env(repository_root))


def _snapshot_cache_path(
    *,
    cache_root: Path | None,
    snapshot_type: str,
    target: str,
    profile: str | None,
) -> Path | None:
    if cache_root is None:
        return None
    payload = _snapshot_cache_context(
        snapshot_type=snapshot_type,
        target=target,
        profile=profile,
    )
    digest = hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).hexdigest()
    return (
        Path(cache_root) / "finance_ashare" / "snapshot_partitions" / f"{digest}.json"
    )


def _snapshot_cache_schema_version(snapshot_type: str) -> str:
    base_version = _SNAPSHOT_CACHE_SCHEMA_VERSIONS.get(snapshot_type, "1")
    if snapshot_type in _UZI_FETCHER_BY_SNAPSHOT_TYPE:
        return f"{base_version}+{_UZI_NATIVE_SNAPSHOT_CACHE_SCHEMA_VERSION}"
    return base_version


def _snapshot_cache_context(
    *,
    snapshot_type: str,
    target: str,
    profile: str | None,
) -> dict[str, Any]:
    """Describe the Pack-owned raw Provider cache, not a reusable Board fact."""

    cache_profile = (
        ""
        if _uses_uzi_resume_cache(snapshot_type)
        else str(profile or "").strip().lower()
    )
    return {
        "cache_layer": "provider_raw",
        "domain_id": "finance_ashare",
        "artifact_type": "snapshot",
        "snapshot_type": snapshot_type,
        "provider": _SNAPSHOT_PROVIDER_HINTS.get(snapshot_type, snapshot_type),
        "schema_version": _snapshot_cache_schema_version(snapshot_type),
        "target": str(target).strip(),
        "profile": cache_profile,
    }


def _snapshot_quality(snapshot: dict[str, Any]) -> str:
    facts = snapshot.get("facts") if isinstance(snapshot.get("facts"), dict) else {}
    declared = (
        str(
            snapshot.get("quality_status")
            or snapshot.get("status")
            or facts.get("availability")
            or ""
        )
        .strip()
        .lower()
    )
    if declared in _UNAVAILABLE_QUALITY_STATUSES:
        return declared
    return "degraded" if snapshot.get("degraded") else "available"


def _normalized_security_code(value: Any) -> str:
    """Return the six-digit A-share code used by UZI row payloads."""

    text = str(value or "").strip().upper()
    if not text:
        return ""
    for token in (
        text.split(".", 1)[0],
        text[2:] if text[:2] in {"SH", "SZ", "BJ"} else text,
    ):
        digits = "".join(character for character in token if character.isdigit())
        if len(digits) >= 6:
            return digits[-6:]
    return ""


def _rows_include_symbol(rows: Any, *, symbol: str) -> bool:
    if not isinstance(rows, list) or not rows:
        return False
    target = _normalized_security_code(symbol)
    if not target:
        return False
    code_fields = ("代码", "股票代码", "证券代码", "symbol", "ticker", "code")
    return any(
        isinstance(row, dict)
        and any(
            _normalized_security_code(row.get(field)) == target
            for field in code_fields
            if row.get(field) is not None
        )
        for row in rows
    )


def _capital_flow_has_target_observation(
    data: dict[str, Any],
    *,
    symbol: str,
) -> bool:
    """Reject the fixed UZI capital-flow skeleton as a real observation.

    The pinned fetcher always returns quarter labels and zero-valued series,
    and its current GDHS call can return an unrelated all-market slice.  Those
    values keep the upstream payload intact but must not make the host claim
    that target-security capital-flow data is available.
    """

    main_flow = data.get("main_fund_flow_20d")
    if isinstance(main_flow, list) and any(
        isinstance(row, dict) and row for row in main_flow
    ):
        return True

    northbound = data.get("northbound")
    if isinstance(northbound, dict):
        history = northbound.get("flow_history")
        if isinstance(history, list) and any(
            isinstance(row, dict) and row for row in history
        ):
            return True

    for field in (
        "margin_recent",
        "holder_count_history",
        "block_trades_recent",
        "unlock_recent",
    ):
        if _rows_include_symbol(data.get(field), symbol=symbol):
            return True

    unlock_schedule = data.get("unlock_schedule")
    if isinstance(unlock_schedule, list) and any(
        isinstance(row, dict) and row for row in unlock_schedule
    ):
        return True

    institutional = data.get("institutional_history")
    if isinstance(institutional, dict) and any(
        isinstance(value, (int, float)) and not isinstance(value, bool) and value != 0
        for field in ("fund", "qfii", "shehui")
        for value in (institutional.get(field) or [])
    ):
        return True

    market_value_history = data.get("mv_history_30d")
    return isinstance(market_value_history, list) and any(
        isinstance(row, dict) and row for row in market_value_history
    )


def _uzi_pipeline_quality_floor(
    *,
    snapshot_type: str,
    symbol: str,
    data: dict[str, Any],
    pipeline_meta: dict[str, Any],
    error: str,
) -> tuple[str | None, list[str], list[str]]:
    """Project native field quality while retaining the native ERROR short circuit."""
    del symbol
    from research_system.market_data.native_field_contracts import native_field_quality

    if error or str(pipeline_meta.get("quality") or "").lower() == "error":
        return "data_gap", list(pipeline_meta.get("data_gaps") or []), ["uzi_pipeline_error"]
    dimension = _UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    if dimension is None:
        return None, [], []
    result = native_field_quality(dimension, {"raw": data})
    quality = result["quality"]
    return (
        {"full": "available", "partial": "degraded", "missing": "data_gap"}[quality],
        result["data_gaps"],
        [] if quality == "full" else [f"uzi_pipeline_{quality}"],
    )


def _apply_quality_floor(declared: str, quality_floor: str | None) -> str:
    return quality_floor if quality_floor is not None else declared


def _load_snapshot_cache(
    *,
    cache_root: Path | None,
    snapshot_type: str,
    target: str,
    profile: str | None,
    allow_expired: bool = False,
) -> dict[str, Any] | None:
    path = _snapshot_cache_path(
        cache_root=cache_root,
        snapshot_type=snapshot_type,
        target=target,
        profile=profile,
    )
    if path is None:
        return None
    payload = read_json(path)
    if not isinstance(payload, dict) or not isinstance(payload.get("snapshot"), dict):
        return None
    if payload.get("cache_layer") != "provider_raw":
        return None
    if payload.get("cache_context") != _snapshot_cache_context(
        snapshot_type=snapshot_type,
        target=target,
        profile=profile,
    ):
        return None
    try:
        expires_at = datetime.fromisoformat(str(payload.get("expires_at") or ""))
    except ValueError:
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc) and not allow_expired:
        return None
    snapshot = dict(payload["snapshot"])
    if _snapshot_quality(snapshot) != "available":
        # Degraded/data-gap records remain inspectable on disk but can never
        # silently become a reusable fact in a later Run.
        return None
    return snapshot


def _save_snapshot_cache(
    *,
    cache_root: Path | None,
    snapshot_type: str,
    target: str,
    profile: str | None,
    snapshot: dict[str, Any],
) -> None:
    path = _snapshot_cache_path(
        cache_root=cache_root,
        snapshot_type=snapshot_type,
        target=target,
        profile=profile,
    )
    if path is None:
        return
    safe_snapshot = normalize_json_value(snapshot)
    if not isinstance(safe_snapshot, dict):
        raise TypeError("snapshot cache payload must normalize to an object")
    now = datetime.now(timezone.utc)
    ttl = _SNAPSHOT_CACHE_TTLS.get(snapshot_type, _DEFAULT_SNAPSHOT_CACHE_TTL)
    cache_context = _snapshot_cache_context(
        snapshot_type=snapshot_type,
        target=target,
        profile=profile,
    )
    write_json(
        path,
        {
            "cache_layer": "provider_raw",
            "domain_id": "finance_ashare",
            "artifact_type": "snapshot",
            "snapshot_type": snapshot_type,
            "provider": _SNAPSHOT_PROVIDER_HINTS.get(snapshot_type, snapshot_type),
            "schema_version": cache_context["schema_version"],
            "profile": str(profile or "").strip().lower() or None,
            "cache_context": cache_context,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
            "quality_status": _snapshot_quality(safe_snapshot),
            "snapshot": safe_snapshot,
        },
    )


def _missing_scope_snapshot(*, query: str, snapshot_type: str) -> dict[str, Any]:
    return {
        "snapshot_type": snapshot_type,
        "query": query,
        "facts": {
            "availability": "no_data",
            "data_gap": [f"{snapshot_type}_scope_missing"],
        },
        "degraded": True,
        "degrade_reason": f"{snapshot_type}_scope_missing",
        "missing_fields": ["sector"],
        "source": {"provider_id": "finance_pack.scope_resolver"},
    }


def collect_snapshot_bundle(
    *,
    query: str,
    symbols: Iterable[str],
    snapshot_types: Iterable[str],
    intent: str,
    sector: str | None = None,
    candidate_pool_size: int = 8,
    enrichment_top_n: int = 2,
    skip_enrichment: bool = False,
    no_resume: bool = False,
    cancellation=None,
    security_master: AShareSecurityMaster | None = None,
    cache_root: Path | None = None,
    research_profile: str | None = None,
    provider_registry: VendorProviderRegistry | None = None,
    progress_callback=None,
) -> dict[str, Any]:
    """Build a traceable candidate universe and its staged snapshot collection."""
    requested = list(
        dict.fromkeys(str(item).strip() for item in snapshot_types if str(item).strip())
    )
    providers = provider_registry or _default_provider_registry()
    resolved_symbols = _unique_symbols(symbols)
    universe_rows: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    universe_source = "structured_symbols" if resolved_symbols else ""

    sector_requested = "sector" in requested or intent in {
        "stock_screen",
        "sector_research",
    }
    policy_requested = "policy" in requested
    sector_snapshot: dict[str, Any] | None = None
    if sector and sector_requested and not _cancelled(cancellation):
        sector_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="sector",
            target=sector,
            profile=research_profile,
        )
        if sector_snapshot is None:
            sector_snapshot = _instantiate_skill(SectorSnapshotSkill, providers).run(
                query=sector
            )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="sector",
                target=sector,
                profile=research_profile,
                snapshot=sector_snapshot,
            )
        snapshots.append(sector_snapshot)
        universe_rows = _normalize_constituents(_constituents(sector_snapshot))
        if universe_rows:
            universe_source = "sector_constituents"

    if sector and policy_requested and not _cancelled(cancellation):
        policy_snapshot = _load_snapshot_cache(
            cache_root=cache_root,
            snapshot_type="policy",
            target=sector,
            profile=research_profile,
        )
        if policy_snapshot is None:
            policy_snapshot = _instantiate_skill(PolicySnapshotSkill, providers).run(
                query=query,
                sector=sector,
                constituents=_constituents(sector_snapshot),
            )
            _save_snapshot_cache(
                cache_root=cache_root,
                snapshot_type="policy",
                target=sector,
                profile=research_profile,
                snapshot=policy_snapshot,
            )
        snapshots.append(policy_snapshot)

    if intent == "sector_research":
        return _bundle_result(
            snapshots=snapshots,
            symbols=[
                str(row.get("symbol") or "")
                for row in universe_rows
                if row.get("symbol")
            ],
            requested=requested,
            universe_rows=universe_rows,
            universe_source=universe_source or "sector_unavailable",
            enrichment_targets=[],
            query=query,
            intent=intent,
            research_profile=research_profile,
            settings=providers.settings,
            cancellation=cancellation,
            parallelism="per_snapshot_dimension",
        )

    pool_size = max(int(candidate_pool_size), 1)
    if intent == "stock_screen":
        if universe_rows:
            universe_rows = universe_rows[:pool_size]
        else:
            master = security_master or AShareSecurityMaster()
            universe_rows = master.candidate_universe(
                limit=pool_size, supplied_symbols=resolved_symbols
            )
            if universe_rows:
                universe_source = (
                    "structured_symbols"
                    if resolved_symbols
                    else "ashare_liquidity_ranked"
                )
        if universe_rows:
            resolved_symbols = _unique_symbols(
                [row.get("symbol") for row in universe_rows if row.get("symbol")]
            )
        else:
            resolved_symbols = resolved_symbols[:pool_size]

    symbol_types = [item for item in requested if item in _SYMBOL_SKILLS]
    if intent == "stock_screen":
        symbol_types = [
            item
            for item in _SCREEN_BASE_TYPES
            if item in symbol_types or not symbol_types
        ]
        if not symbol_types:
            symbol_types = list(_SCREEN_BASE_TYPES)
    if symbol_types:
        snapshots.extend(
            collect_snapshots(
                query=query,
                symbols=resolved_symbols,
                snapshot_types=symbol_types,
                sector=None,
                cancellation=cancellation,
                cache_root=cache_root,
                research_profile=research_profile,
                provider_registry=providers,
                progress_callback=progress_callback,
                uzi_root_route=intent in _UZI_ROOT_ROUTE_INTENTS,
                uzi_root_route_mode=(
                    "multi" if intent in _UZI_MULTI_ROOT_INTENTS else "single"
                ),
                no_resume=no_resume,
            )
        )

    enrichment_targets: list[str] = []
    if (
        intent == "stock_screen"
        and not skip_enrichment
        and not _cancelled(cancellation)
    ):
        enrichment_targets = resolved_symbols[: max(int(enrichment_top_n), 0)]
        if enrichment_targets:
            snapshots.extend(
                collect_snapshots(
                    query=query,
                    symbols=enrichment_targets,
                    snapshot_types=_SCREEN_ENRICHMENT_TYPES,
                    sector=None,
                    cancellation=cancellation,
                    cache_root=cache_root,
                    research_profile=research_profile,
                    provider_registry=providers,
                    progress_callback=progress_callback,
                    uzi_root_route=False,
                )
            )

    return _bundle_result(
        snapshots=snapshots,
        symbols=resolved_symbols,
        requested=requested,
        universe_rows=universe_rows,
        universe_source=universe_source
        or ("structured_symbols" if resolved_symbols else "unavailable"),
        enrichment_targets=enrichment_targets,
        query=query,
        intent=intent,
        research_profile=research_profile,
        settings=providers.settings,
        cancellation=cancellation,
        parallelism=(
            "per_symbol_uzi_pipeline"
            if intent in _UZI_ROOT_ROUTE_INTENTS
            else "per_snapshot_dimension"
        ),
    )


def _unique_symbols(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        symbol = str(value or "").strip()
        if symbol and symbol not in result:
            result.append(symbol)
    return result


def _constituents(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return []
    facts = snapshot.get("facts") if isinstance(snapshot.get("facts"), dict) else {}
    rows = (
        facts.get("top_constituents") or facts.get("constituent_breadth_source") or []
    )
    return [dict(row) for row in rows if isinstance(row, dict)]


def _constituent_symbols(snapshot: dict[str, Any] | None) -> list[str]:
    result: list[str] = []
    for row in _constituents(snapshot):
        symbol = str(row.get("code") or row.get("symbol") or "").strip()
        if symbol and symbol not in result:
            result.append(symbol)
    return result


def _normalize_constituents(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("code") or row.get("symbol") or "").strip()
        if not symbol:
            continue
        result.append(
            {
                "symbol": symbol,
                "name": str(row.get("name") or symbol),
                "amount": row.get("amount") or row.get("成交额"),
                "market_cap": row.get("market_cap") or row.get("总市值"),
                "latest_price": row.get("latest_price")
                or row.get("price")
                or row.get("最新价"),
                "pct_change": row.get("pct_change") or row.get("涨跌幅"),
                "source": "sector_snapshot",
            }
        )
    return result


def _bundle_result(
    *,
    snapshots: list[dict[str, Any]],
    symbols: list[str],
    requested: list[str],
    universe_rows: list[dict[str, Any]],
    universe_source: str,
    enrichment_targets: list[str],
    query: str,
    research_profile: str | None,
    settings: Settings,
    intent: str | None = None,
    cancellation: Any | None = None,
    parallelism: str = "per_snapshot_dimension",
) -> dict[str, Any]:
    # Execute the pinned suggested-fix worklist until every real action either
    # resolves its target or records an explicit exhaustion reason.  There is
    # deliberately no fixed retry/round count.
    normalized_snapshots = [
        _normalize_snapshot_quality(snapshot) for snapshot in snapshots
    ]
    integrity_before = assess_integrity(normalized_snapshots, symbols)
    selected_profile = str(research_profile or "").strip().lower()
    normalized_intent = str(intent or "").strip()
    profileless_uzi_command = normalized_intent == "quick_scan" or (
        normalized_intent.startswith("uzi_")
        and normalized_intent not in _UZI_ROOT_ROUTE_INTENTS
    )
    if not selected_profile and not profileless_uzi_command:
        raise ValueError("research_profile is required; choose lite, medium or deep")
    if profileless_uzi_command:
        command_stage_disabled = {
            "schema_version": "uzi-3.9.4-agent-os-v1",
            "profile": selected_profile or "uzi_command",
            "enabled": False,
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "attempts": [],
            "disabled_reason": "standalone_uzi_command",
        }
        qualitative_recovery = dict(command_stage_disabled)
        playwright_recovery = dict(command_stage_disabled)
        qualitative_agent_evidence = dict(command_stage_disabled)
        strict_recovery = dict(command_stage_disabled)
    elif selected_profile in {"lite", "medium", "deep"}:
        route_failed_symbols = {
            str(snapshot.get("symbol") or "").strip()
            for snapshot in normalized_snapshots
            if isinstance(snapshot, dict)
            and isinstance(snapshot.get("facts"), dict)
            and snapshot["facts"].get("_uzi_symbol_route_failed") is True
            and str(snapshot.get("symbol") or "").strip()
        }
        recovery_snapshots = [
            snapshot
            for snapshot in normalized_snapshots
            if str(snapshot.get("symbol") or "").strip() not in route_failed_symbols
        ]
        recovery_symbols = [
            symbol
            for symbol in symbols
            if str(symbol).strip() not in route_failed_symbols
        ]
        has_native_payload = any(
            isinstance((snapshot.get("facts") or {}).get("_uzi_raw_result"), dict)
            for snapshot in recovery_snapshots
            if isinstance(snapshot, dict) and isinstance(snapshot.get("facts"), dict)
        )
        if has_native_payload:
            # UZI 3.9.4 first completes Stage 1's six-dimension MX→DDGS and
            # profile-scoped Playwright autofill.  The Agent then exhausts the
            # integrity suggested-fix worklist before the three parallel
            # task2.5 evidence groups are frozen for the analysis node.
            qualitative_recovery = recover_qualitative_snapshots(
                recovery_snapshots,
                query=query,
                symbols=recovery_symbols,
                profile=selected_profile,
                settings=settings,
            )
            playwright_recovery = recover_playwright_snapshots(
                recovery_snapshots,
                query=query,
                symbols=recovery_symbols,
                profile=selected_profile,
                settings=settings,
            )
            strict_recovery = recover_suggested_fixes_until_exhausted(
                recovery_snapshots,
                query=query,
                symbols=recovery_symbols,
                profile=selected_profile,
                settings=settings,
                cancellation=cancellation,
            )
            qualitative_agent_evidence = collect_qualitative_agent_evidence(
                recovery_snapshots,
                query=query,
                symbols=recovery_symbols,
                profile=selected_profile,
                settings=settings,
                cancellation=cancellation,
            )
        else:
            stage_disabled = {
                "schema_version": "uzi-3.9.4-agent-os-v1",
                "profile": selected_profile,
                "enabled": False,
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "attempts": [],
                "disabled_reason": "native_uzi_payload_unavailable",
            }
            qualitative_recovery = dict(stage_disabled)
            playwright_recovery = dict(stage_disabled)
            qualitative_agent_evidence = dict(stage_disabled)
            strict_recovery = {
                **stage_disabled,
                "schema_version": "uzi-3.9.4-suggested-fix-loop-v1",
                "critical_cleared": False,
                "exhausted": True,
                "exhausted_reason": "native_uzi_payload_unavailable",
                "round_limit": None,
            }
    elif selected_profile == "workspace_market_data":
        # Non-UZI workspaces (for example the standalone market-data view)
        # share the collector but must not silently enter an analysis profile.
        qualitative_recovery = {
            "schema_version": "uzi-3.9.4-agent-os-v1",
            "profile": selected_profile,
            "enabled": False,
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "attempts": [],
            "disabled_reason": "non_uzi_collection_profile",
        }
        playwright_recovery = dict(qualitative_recovery)
        qualitative_agent_evidence = dict(qualitative_recovery)
        strict_recovery = dict(qualitative_recovery)
    else:
        raise ValueError("research_profile must be lite, medium or deep")
    normalized_snapshots = [
        _normalize_snapshot_quality(snapshot) for snapshot in normalized_snapshots
    ]
    integrity_after = assess_integrity(normalized_snapshots, symbols)
    integrity = {
        **integrity_after,
        "before_recovery": integrity_before,
        "after_recovery": integrity_after,
    }
    collected_types = list(
        dict.fromkeys(
            str(snapshot.get("snapshot_type") or "")
            for snapshot in normalized_snapshots
            if isinstance(snapshot, dict) and snapshot.get("snapshot_type")
        )
    )
    degraded_rows = [
        snapshot
        for snapshot in normalized_snapshots
        if isinstance(snapshot, dict)
        and str(snapshot.get("quality_status") or "") in _UNAVAILABLE_QUALITY_STATUSES
    ]
    quality_counts: dict[str, int] = {}
    for snapshot in normalized_snapshots:
        quality = str(snapshot.get("quality_status") or "no_data")
        quality_counts[quality] = quality_counts.get(quality, 0) + 1
    if not normalized_snapshots:
        collection_quality = "no_data"
    elif quality_counts.get("available", 0) == 0:
        collection_quality = next(
            (
                status
                for status in (
                    "degraded",
                    "rate_limited",
                    "provider_unavailable",
                    "parse_failed",
                    "no_data",
                    "data_gap",
                )
                if quality_counts.get(status, 0)
            ),
            "no_data",
        )
    elif degraded_rows:
        collection_quality = "degraded"
    else:
        collection_quality = "available"
    return {
        "snapshots": normalized_snapshots,
        "symbols": _unique_symbols(symbols),
        "candidate_universe": universe_rows,
        "collection": {
            "universe_source": universe_source,
            "candidate_count": len(universe_rows) if universe_rows else len(symbols),
            "requested_snapshot_types": requested,
            "collected_snapshot_types": collected_types,
            "enrichment_snapshot_types": list(_SCREEN_ENRICHMENT_TYPES),
            "enrichment_targets": enrichment_targets,
            "quality_status": collection_quality,
            "quality_counts": quality_counts,
            "degraded": bool(degraded_rows) or not bool(normalized_snapshots),
            "degrade_reasons": list(
                dict.fromkeys(
                    str(
                        snapshot.get("degrade_reason")
                        or (snapshot.get("degrade_reasons") or [None])[0]
                        or "snapshot_degraded"
                    )
                    for snapshot in degraded_rows
                )
            ),
            "parallelism": parallelism,
            "uzi_integrity": integrity,
            "uzi_recovery": _recovery_summary(
                normalized_snapshots,
                qualitative=qualitative_recovery,
                playwright=playwright_recovery,
                agent_evidence=qualitative_agent_evidence,
                strict=strict_recovery,
            ),
        },
    }


def _recovery_summary(
    snapshots: list[dict[str, Any]],
    *,
    qualitative: dict[str, Any] | None = None,
    playwright: dict[str, Any] | None = None,
    agent_evidence: dict[str, Any] | None = None,
    strict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    strict_payload = dict(strict or {})
    attempts = []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        facts = snapshot.get("facts") if isinstance(snapshot.get("facts"), dict) else {}
        recovery = (
            facts.get("_uzi_recovery")
            if isinstance(facts.get("_uzi_recovery"), dict)
            else None
        )
        if recovery is not None:
            attempts.append(
                {
                    "stage": "mx_ddgs",
                    "symbol": snapshot.get("symbol"),
                    "snapshot_type": snapshot.get("snapshot_type"),
                    "status": recovery.get("status"),
                    "source_id": recovery.get("source"),
                    "query": recovery.get("query"),
                }
            )
        playwright_fact = (
            facts.get("_uzi_playwright_recovery")
            if isinstance(facts.get("_uzi_playwright_recovery"), dict)
            else None
        )
        if playwright_fact is not None:
            attempts.append(
                {
                    "stage": "playwright",
                    "symbol": snapshot.get("symbol"),
                    "snapshot_type": snapshot.get("snapshot_type"),
                    "status": playwright_fact.get("status"),
                    "source_ids": playwright_fact.get("source_ids"),
                    "trigger_reason": playwright_fact.get("trigger_reason"),
                }
            )
    return {
        "schema_version": "uzi-3.9.4-agent-os-v1",
        "stage_order": [
            "primary_providers",
            "integrity_check",
            "mx_api",
            "ddgs",
            "playwright",
            "suggested_fix_loop",
            "qualitative_agent_evidence",
            "integrity_recheck",
        ],
        "order": ["mx_api", "ddgs", "playwright"],
        "attempted": int(strict_payload.get("attempted") or 0) + len(attempts),
        "succeeded": int(strict_payload.get("succeeded") or 0)
        + sum(row.get("status") == "available" for row in attempts),
        "failed": int(strict_payload.get("failed") or 0)
        + sum(row.get("status") != "available" for row in attempts),
        "attempts": [*list(strict_payload.get("attempts") or []), *attempts],
        "strict_stage": strict_payload,
        "qualitative_stage": dict(qualitative or {}),
        "playwright_stage": dict(playwright or {}),
        "qualitative_agent_evidence_stage": dict(agent_evidence or {}),
    }


def _normalize_snapshot_quality(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Promote source quality to a stable per-dimension contract."""

    if str(snapshot.get("snapshot_type") or "") in _UZI_FETCHER_BY_SNAPSHOT_TYPE:
        normalized = _apply_dimension_quality_contract(snapshot)
        normalized["scope"] = (
            "symbol" if str(normalized.get("symbol") or "").strip()
            else "sector" if normalized.get("sector") or normalized.get("snapshot_type") in {"macro", "industry", "policy"}
            else "symbol"
        )
        normalized["data_period"] = str(normalized.get("data_period") or normalized.get("snapshot_date") or "") or None
        return normalized

    normalized = dict(snapshot)
    facts = (
        dict(normalized.get("facts"))
        if isinstance(normalized.get("facts"), dict)
        else {}
    )
    normalized["facts"] = facts
    declared = (
        str(
            normalized.get("quality_status")
            or normalized.get("status")
            or facts.get("availability")
            or ""
        )
        .strip()
        .lower()
    )
    if declared not in {"available", *_UNAVAILABLE_QUALITY_STATUSES}:
        declared = "degraded" if bool(normalized.get("degraded")) else "available"
    if bool(normalized.get("degraded")) and declared == "available":
        declared = "degraded"
    if declared in _UNAVAILABLE_QUALITY_STATUSES and not bool(
        normalized.get("degraded")
    ):
        normalized["degraded"] = True
    raw_result = facts.get("_uzi_raw_result")
    pipeline_meta = (
        raw_result.get("_pipeline")
        if isinstance(raw_result, dict)
        and isinstance(raw_result.get("_pipeline"), dict)
        else {}
    )
    raw_data = (
        raw_result.get("data")
        if isinstance(raw_result, dict) and isinstance(raw_result.get("data"), dict)
        else {}
    )
    raw_error = (
        str((raw_result or {}).get("error") or pipeline_meta.get("error") or "").strip()
        if isinstance(raw_result, dict)
        else ""
    )
    quality_floor, pipeline_gaps, pipeline_reasons = _uzi_pipeline_quality_floor(
        snapshot_type=str(normalized.get("snapshot_type") or ""),
        symbol=str(
            (raw_result or {}).get("full")
            or (raw_result or {}).get("ticker")
            or normalized.get("symbol")
            or ""
        )
        if isinstance(raw_result, dict)
        else str(normalized.get("symbol") or ""),
        data=dict(raw_data),
        pipeline_meta=dict(pipeline_meta),
        error=raw_error,
    )
    declared = _apply_quality_floor(declared, quality_floor)
    normalized["degraded"] = declared != "available"
    reasons = [
        str(item).strip()
        for item in (
            list(normalized.get("degrade_reasons") or [])
            + (
                [normalized.get("degrade_reason")]
                if normalized.get("degrade_reason")
                else []
            )
            + list(facts.get("data_gap") or [])
            + pipeline_reasons
        )
        if str(item).strip()
    ]
    normalized["quality_status"] = declared
    normalized["degrade_reasons"] = list(dict.fromkeys(reasons))
    normalized["missing_fields"] = list(
        dict.fromkeys(
            str(item).strip()
            for item in list(normalized.get("missing_fields") or []) + pipeline_gaps
            if str(item).strip()
        )
    )
    facts["availability"] = declared
    normalized["scope"] = (
        "symbol"
        if str(normalized.get("symbol") or "").strip()
        else "sector"
        if normalized.get("sector")
        or str(normalized.get("snapshot_type") or "") in {"sector", "policy", "macro"}
        else "symbol"
    )
    normalized["data_period"] = (
        str(normalized.get("data_period") or normalized.get("snapshot_date") or "")
        or None
    )
    return normalized


def _cancelled(cancellation) -> bool:
    return bool(cancellation is not None and cancellation.is_set())


__all__ = ["collect_snapshot_bundle", "collect_snapshots"]
