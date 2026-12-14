from __future__ import annotations

import hashlib
import importlib
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from types import FunctionType
from typing import Any

from . import skill_schedule
from .search_budget import CURRENT_BUDGET_PATH, bind_native_counter
from .skill_envelope import CONTRACT_VERSION as SKILL_ENVELOPE_VERSION
from .skill_envelope import load_skill_previous, skill_envelope_scope
from .source_priority import (
    legacy_collection_with_priority, prefer_dimension, run_pipeline_dimension,
    source_policy_cache_key, install_native_provider_priority, install_native_industry_priority, source_deadline_scope, SourceDeadline,
)

UZI_SOURCE_COMMIT = "1306528f989987a79547d550f206ad93e48c5772"
UZI_REPORT_SOURCE_COMMIT = "1306528f989987a79547d550f206ad93e48c5772"
UZI_REPORT_VERSION = "3.9.4"
UZI_REPORT_TEMPLATE_SHA256 = "1984dbf7a5c07dc35e0bd553082c7fe2ab7dffa4c5eb2e23c942fcd4c98ad7c8"
UZI_REPORT_RENDERER_SHA256 = {
    "lib/report/dim_viz.py": "57471b7890aafb05815414eb82c14a79b0e5e2d3f10627c48ce31f74c921b7ec",
    "lib/report/institutional.py": "bdd8a8feb7485a99c33f9424d1cfffba468b685fec21a35d71d9b1756f5b6799",
    "lib/report/panel_cards.py": "aa2c4148138f2c2ff30b772acac9fc7bded99287719086ae2b786b02d1b2818d",
    "lib/report/svg_primitives.py": "2b13c6fdc9bfc1a5182a39c74d75d8c14ce1d52c26b7e88ae32975d1b547f93e",
}
UZI_PURE_PYTHON_TREE_SHA256 = "3ba349ff38ce5d60a5e7518f1acbdb9021fbe87c287fc70bbf7d03cd8dee5b30"
UZI_COMMAND_TREE_SHA256 = "e4bedf13fae4dbe429ed1816a235b61a96a179a2b6aa4588421a17d34c2c33e6"
UZI_ANALYST_ASSET_TREE_SHA256 = "616191f27b7d336241d113a80bfb22e3b9635451d26a875a2b5f4a79cbb38b67"
UZI_STANDALONE_SKILL_TREE_SHA256 = "8bc93074f001fa97154629dcd33cf5a6dfed653cf79d954fa883570be0a4f1ca"

UZI_FETCHER_IDS: tuple[str, ...] = (
    "0_basic",
    "1_financials",
    "2_kline",
    "3_macro",
    "4_peers",
    "5_chain",
    "6_research",
    "7_industry",
    "8_materials",
    "9_futures",
    "10_valuation",
    "11_governance",
    "12_capital_flow",
    "13_policy",
    "14_moat",
    "15_events",
    "16_lhb",
    "17_sentiment",
    "18_trap",
    "19_contests",
    "6_fund_holders",
    "similar_stocks",
)

UZI_COMMAND_IDS: tuple[str, ...] = (
    "analyze-stock",
    "quick-scan",
    "panel-only",
    "scan-trap",
    "dcf",
    "comps",
    "lbo",
    "segmental-model",
    "initiate",
    "earnings",
    "catalysts",
    "thesis",
    "screen",
    "dd",
    "ic-memo",
    "ai-readiness",
    "earnings-preview",
    "model-update",
    "returns",
    "rebalance",
)


@dataclass(frozen=True)
class _FetcherSpec:
    module: str
    invoke: Callable[[Callable[..., dict[str, Any]], str, str, dict[str, Any], dict[str, Any]], dict[str, Any]]


def _ticker_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    _dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return main(ticker)


@dataclass(frozen=True)
class _PeersBasicDataSources:
    original: Any
    target: str
    basic: dict[str, Any]
    parse_ticker: Callable[..., Any]

    def fetch_basic(self, ticker_info: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        requested = self.parse_ticker(str(getattr(ticker_info, "full", ticker_info)))
        if requested.full == self.target:
            return deepcopy(self.basic)
        return self.original.fetch_basic(ticker_info, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.original, name)


@dataclass(frozen=True)
class _FixedBasicLibView:
    original: Any
    data_sources: _PeersBasicDataSources

    def __getattr__(self, name: str) -> Any:
        return getattr(self.original, name)


def _peers_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return _fixed_basic_main(main, ticker, dependencies, error_prefix="peers")(ticker)


def _fixed_basic_ticker_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return _fixed_basic_main(main, ticker, dependencies)(ticker)


def _local_fixed_basic_ticker_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return _fixed_basic_main(main, ticker, dependencies, bind_local_imports=True)(ticker)


def _fixed_basic_main(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    dependencies: dict[str, Any],
    *,
    error_prefix: str = "fixed",
    bind_local_imports: bool = False,
) -> Callable[..., dict[str, Any]]:
    """Bind target basic only for inspected global-ds/local-import entries.

    The complete root pipeline does not use this boundary. Helpers retain
    their original globals (including other-stock lookups in similar_stocks).
    Local imports opt in to a private builtins map; shared builtins, sys.modules,
    data sources and caches are never patched.
    """
    if "0_basic" not in dependencies:
        return main
    dependency = dependencies["0_basic"]
    if not isinstance(dependency, Mapping) or not isinstance(dependency.get("data"), Mapping):
        raise ValueError(f"{error_prefix}_basic_dependency_invalid")
    if not isinstance(main, FunctionType):
        raise ValueError(f"{error_prefix}_native_entry_invalid")
    global_ds = "ds" in main.__globals__
    local_ds = bind_local_imports and {"lib", "data_sources"}.issubset(main.__code__.co_names)
    if not global_ds and not local_ds:
        raise ValueError(f"{error_prefix}_native_entry_invalid")
    parse_ticker = importlib.import_module("lib.market_router").parse_ticker
    target = parse_ticker(ticker)
    basic = deepcopy(dict(dependency["data"]))
    for identity, bare_code in ((dependency.get("ticker"), False), (basic.get("code"), True)):
        if identity is None or identity == "":
            continue
        try:
            # Native code omits the venue (7203 for 7203.T, BP for BP.L).
            # Resolve the target once; do not reinterpret its bare code as a
            # different listing while checking the dependency envelope.
            matched = (
                bare_code and str(identity).strip().upper().replace(" ", "") == target.code
                or parse_ticker(str(identity)).full == target.full
            )
        except (TypeError, ValueError):
            raise ValueError(f"{error_prefix}_basic_dependency_invalid") from None
        if not matched:
            raise ValueError(f"{error_prefix}_basic_dependency_ticker_mismatch")

    original_ds = main.__globals__["ds"] if global_ds else importlib.import_module("lib.data_sources")
    data_sources = _PeersBasicDataSources(original_ds, target.full, basic, parse_ticker)
    scoped_globals = dict(main.__globals__)
    if global_ds:
        scoped_globals["ds"] = data_sources
    if local_ds:
        private_builtins = dict(main.__builtins__)
        original_import = private_builtins["__import__"]

        def scoped_import(name, globals=None, locals=None, fromlist=(), level=0):
            imported = original_import(name, globals, locals, fromlist, level)
            # Only the pinned main's absolute `from lib import data_sources`.
            # Qualified/relative imports and helper functions remain native.
            if level == 0 and name == "lib" and "data_sources" in (fromlist or ()):
                return _FixedBasicLibView(imported, data_sources)
            return imported

        private_builtins["__import__"] = scoped_import
        scoped_globals["__builtins__"] = private_builtins

    # Native main's code/closure and helpers are unchanged. Only this call's
    # globals get a source proxy; never patch shared ds/module state (other
    # symbols and same-ticker revisions can execute concurrently).
    scoped = FunctionType(
        main.__code__,
        scoped_globals,
        main.__name__, main.__defaults__, main.__closure__,
    )
    scoped.__kwdefaults__ = main.__kwdefaults__
    scoped.__module__ = main.__module__
    scoped.__qualname__ = main.__qualname__
    scoped.__annotations__ = main.__annotations__
    scoped.__dict__.update(main.__dict__)
    return scoped


def _industry_call(
    main: Callable[..., dict[str, Any]],
    _ticker: str,
    industry: str,
    _dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return main(industry)


def _materials_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    industry: str,
    dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    return _fixed_basic_main(main, ticker, dependencies, bind_local_imports=True)(ticker or industry)


def _futures_call(
    main: Callable[..., dict[str, Any]],
    _ticker: str,
    industry: str,
    dependencies: dict[str, Any],
    _options: dict[str, Any],
) -> dict[str, Any]:
    materials = dependencies.get("8_materials") or {}
    detail = (materials.get("data") or {}).get("materials_detail")
    return main(industry, detail if isinstance(detail, list) else None)


def _fund_holders_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    _dependencies: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    limit = options.get("limit")
    stats_top_n = options.get("fund_stats_top_n")
    if stats_top_n is None:
        return main(ticker, limit=int(limit) if limit is not None else None)
    # UZI's apply_profile_to_env sets this process variable before collection.
    # Agent OS may run different profiles concurrently, so scope the exact
    # variable to this one native call and restore it under a lock.
    with _FUND_PROFILE_ENV_LOCK:
        previous = os.environ.get("UZI_FUND_STATS_TOP")
        try:
            os.environ["UZI_FUND_STATS_TOP"] = str(int(stats_top_n))
            return main(ticker, limit=int(limit) if limit is not None else None)
        finally:
            if previous is None:
                os.environ.pop("UZI_FUND_STATS_TOP", None)
            else:
                os.environ["UZI_FUND_STATS_TOP"] = previous


def _similar_stocks_call(
    main: Callable[..., dict[str, Any]],
    ticker: str,
    _industry: str,
    dependencies: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    return _fixed_basic_main(main, ticker, dependencies)(ticker, top_n=int(options.get("top_n") or 4))


@contextmanager
def _pipeline_process_job_timeout_scope(
    pipeline_collect: Any,
    *,
    overrides: dict[str, float] | None = None,
):
    """Apply host-owned hard timeouts without editing pinned UZI sources.

    UZI v3 executes fetchers in spawned processes, so a request-scoped timeout
    installed in the Agent OS parent cannot reach those workers.  The pinned
    scheduler already supports a per-job ``timeout_sec``; this narrow wrapper
    only changes that field for explicitly named optional fetchers and restores
    the upstream constructor before the collection lock is released.
    """

    normalized = {
        str(key): float(value)
        for key, value in dict(overrides or {}).items()
        if str(key) and float(value) > 0
    }
    if not normalized:
        yield
        return

    original_process_job = pipeline_collect.ProcessJob

    def process_job_with_host_timeout(*args: Any, **kwargs: Any):
        job = original_process_job(*args, **kwargs)
        timeout_seconds = normalized.get(str(job.key))
        return (
            replace(job, timeout_sec=timeout_seconds)
            if timeout_seconds is not None
            else job
        )

    with UZI_ENVIRONMENT_LOCK:
        pipeline_collect.ProcessJob = process_job_with_host_timeout
        try:
            yield
        finally:
            pipeline_collect.ProcessJob = original_process_job


def _run_pipeline_cache_bound_job(
    cache_root: str,
    target: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    search_budget_path: str | None = None,
    source_deadline: float | None = None,
) -> Any:
    """Initialize the explicit cache path inside a freshly spawned worker.

    Spawn does not inherit the parent's lib.cache module assignments. Bind
    only that module's configuration before executing the unchanged target;
    native cache TTLs, filesystem failures and fetcher exceptions stay intact.
    """
    root = Path(cache_root)
    if not root.is_absolute():
        raise ValueError("UZI spawned cache root must be absolute")
    cache = importlib.import_module("lib.cache")
    previous = cache.CACHE_ROOT
    cache.CACHE_ROOT = root
    try:
        from research_system.adapters.vendors.uzi_search_cache import install_native_search_cache_identity
        install_native_search_cache_identity()
        install_native_provider_priority()
        deadline = float(source_deadline) if source_deadline is not None else None
        with source_deadline_scope(deadline):
            with bind_native_counter(search_budget_path) if search_budget_path else nullcontext():
                return target(*args, **kwargs)
    finally:
        cache.CACHE_ROOT = previous


@contextmanager
def _pipeline_process_cache_scope(module: Any, *, cache_root: Path, cancellation: Any = None):
    """Bind every process target after outer policy/serial wrappers run.

    Enter this scope first, closest to the pinned process scheduler. Otherwise
    the contest wrapper could interpret the cache transport tuple as native
    fetcher arguments. Do not derive this path from a mutable parent module.
    """
    root = str(Path(cache_root).resolve())
    with UZI_ENVIRONMENT_LOCK:
        original_runner = module.run_process_jobs

        def cache_bound_runner(jobs, *, max_workers, overall_timeout):
            budget_path = CURRENT_BUDGET_PATH.get()
            dispatched_at = time.monotonic()
            bound_jobs = [replace(
                job, target=_run_pipeline_cache_bound_job,
                args=(root, job.target, job.args, job.kwargs),
                kwargs={"source_deadline": SourceDeadline(job.timeout_sec, dispatched_at + overall_timeout),
                        **({"search_budget_path": budget_path} if budget_path else {})},
            ) for job in jobs]
            if cancellation is not None:
                return skill_schedule.run_cancellable_source(
                    bound_jobs, max_workers=max_workers, overall_timeout=overall_timeout,
                    cancellation=cancellation,
                )
            return original_runner(
                bound_jobs, max_workers=max_workers, overall_timeout=overall_timeout,
            )

        module.run_process_jobs = cache_bound_runner
        try:
            yield
        finally:
            module.run_process_jobs = original_runner


_FETCHERS: dict[str, _FetcherSpec] = {
    "0_basic": _FetcherSpec("fetch_basic", _ticker_call),
    "1_financials": _FetcherSpec("fetch_financials", _ticker_call),
    "2_kline": _FetcherSpec("fetch_kline", _ticker_call),
    "3_macro": _FetcherSpec("fetch_macro", _industry_call),
    "4_peers": _FetcherSpec("fetch_peers", _peers_call),
    "5_chain": _FetcherSpec("fetch_chain", _ticker_call),
    "6_research": _FetcherSpec("fetch_research", _ticker_call),
    "7_industry": _FetcherSpec("fetch_industry", _industry_call),
    "8_materials": _FetcherSpec("fetch_materials", _materials_call),
    "9_futures": _FetcherSpec("fetch_futures", _futures_call),
    "10_valuation": _FetcherSpec("fetch_valuation", _fixed_basic_ticker_call),
    "11_governance": _FetcherSpec("fetch_governance", _ticker_call),
    "12_capital_flow": _FetcherSpec("fetch_capital_flow", _ticker_call),
    "13_policy": _FetcherSpec("fetch_policy", _industry_call),
    "14_moat": _FetcherSpec("fetch_moat", _fixed_basic_ticker_call),
    "15_events": _FetcherSpec("fetch_events", _local_fixed_basic_ticker_call),
    "16_lhb": _FetcherSpec("fetch_lhb", _fixed_basic_ticker_call),
    "17_sentiment": _FetcherSpec("fetch_sentiment", _fixed_basic_ticker_call),
    "18_trap": _FetcherSpec("fetch_trap_signals", _fixed_basic_ticker_call),
    "19_contests": _FetcherSpec("fetch_contests", _ticker_call),
    "6_fund_holders": _FetcherSpec("fetch_fund_holders", _fund_holders_call),
    "similar_stocks": _FetcherSpec("fetch_similar_stocks", _similar_stocks_call),
}


_IMPORT_LOCK = threading.Lock()
_CONTEST_POLICY_LOCK = threading.RLock()
_FUND_PROFILE_ENV_LOCK = threading.Lock()
UZI_ENVIRONMENT_LOCK = threading.RLock()
_PIPELINE_MINI_RACER_LOCK = threading.Lock()
_MINI_RACER_SENTINEL_OWNER_PREFIX = "cognitrade-timeout-owner="
_PARALLEL_SYMBOL_SCOPE_OPTION = "cognitrade_parallel_symbol_scope"
_PARALLEL_SYMBOL_SCOPE_TOKEN = object()
_PARALLEL_CANCELLATION_OPTION = "_cognitrade_collection_cancellation"
_INITIALIZED_ROOTS: set[Path] = set()


class Uzi392FetcherRuntime:
    """Call the pinned UZI fetchers in process without an external runtime.

    Upstream result dictionaries are returned unchanged. Agent OS projection
    into Snapshot/Artifact envelopes belongs to the calling DomainPack skill.
    """

    def __init__(self, *, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.vendor_root = Path(__file__).resolve().parent
        self.scripts_root = self.vendor_root / "scripts"
        self.source_policy_key = source_policy_cache_key()
        self.cache_root = self.workspace_root / "cache" / "uzi_3_9_2"
        if self.source_policy_key:
            self.cache_root /= self.source_policy_key
        self._initialize_import_boundary()

    def collect(
        self,
        fetcher_id: str,
        *,
        ticker: str,
        industry: str | None = None,
        dependencies: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            spec = _FETCHERS[fetcher_id]
        except KeyError as exc:
            raise ValueError(f"Unsupported UZI 3.9.4 fetcher: {fetcher_id}") from exc
        module = importlib.import_module(spec.module)
        normalized_options = dict(options or {})
        def native_fallback():
            if fetcher_id == "19_contests" and "cognitrade_xueqiu_policy" in normalized_options:
                return _collect_contests_with_policy(
                    module,
                    ticker=str(ticker or "").strip(),
                    policy=dict(normalized_options["cognitrade_xueqiu_policy"] or {}),
                )
            return spec.invoke(
                module.main, str(ticker or "").strip(),
                str(industry or "综合").strip() or "综合",
                dict(dependencies or {}), normalized_options,
            )

        result = prefer_dimension(
            fetcher_id, str(ticker or "").strip(), native_fallback,
            dependencies=dict(dependencies or {}),
        )
        if not isinstance(result, dict):
            raise TypeError(f"UZI fetcher {fetcher_id} returned {type(result).__name__}, expected dict")
        return result

    def collect_symbol(
        self,
        *,
        ticker: str,
        raw_previous: dict[str, Any] | None = None,
        max_workers: int = 6,
        resume: bool = True,
        options: dict[str, Any] | None = None,
        cancellation: Any = None,
    ) -> dict[str, Any]:
        """Run the pinned UZI root collection route once for one symbol.

        UZI 3.9.4's root command selects the v3 pipeline by default, forces
        ``collect_raw_data`` when ``UZI_LEGACY=1``, and falls the whole symbol
        back to legacy only when a preflight guard or the pipeline orchestrator
        raises.  A ``BaseFetcher`` error is already a normal ``DimResult`` and
        therefore must not switch lanes.

        Explicit ``skill`` callers execute the pinned SKILL orchestration with
        request-local process I/O. Native lazy source arguments, profile/resume
        and cache flushes are retained; hard process budgets and source policy
        remain host boundaries. Orchestration errors never rerun the stock.
        """

        normalized_ticker = str(ticker or "").strip()
        if not normalized_ticker:
            raise ValueError("UZI symbol collection requires a ticker")
        normalized_options = dict(options or {})
        if self.source_policy_key and isinstance(raw_previous, dict):
            if raw_previous.get("_uzi_source_policy") != self.source_policy_key:
                raw_previous = {}
        parallel_scope_active = (
            normalized_options.pop(_PARALLEL_SYMBOL_SCOPE_OPTION, None)
            is _PARALLEL_SYMBOL_SCOPE_TOKEN
        )
        scoped_cancellation = normalized_options.pop(_PARALLEL_CANCELLATION_OPTION, None)
        if parallel_scope_active:
            cancellation = scoped_cancellation
        process_timeout_overrides = dict(
            normalized_options.get(
                "cognitrade_pipeline_fetcher_timeout_overrides"
            )
            or {}
        )
        contest_policy = dict(
            normalized_options.get("cognitrade_xueqiu_policy") or {}
        )
        route_mode = str(
            normalized_options.get("cognitrade_root_route_mode") or "single"
        ).strip().lower()
        if route_mode not in {"single", "multi", "skill"}:
            raise ValueError(f"unsupported UZI root route mode: {route_mode}")
        # UZI's dedicated versus/portfolio runners call run_pipeline directly
        # and therefore do not honor the root CLI's UZI_LEGACY switch.
        force_legacy = route_mode == "single" and os.environ.get("UZI_LEGACY") == "1"

        if force_legacy:
            raw = self._collect_symbol_legacy(
                normalized_ticker,
                max_workers=max_workers,
                resume=resume,
                contest_policy=contest_policy,
                contest_policy_scoped=parallel_scope_active,
            )
            return {
                **raw,
                "_uzi_execution": {
                    "lane": "legacy_forced",
                    "fallback_reason": None,
                },
            }

        previous: dict[str, Any] = {}
        try:
            pipeline_run = importlib.import_module("lib.pipeline.run")
            pipeline_collect = importlib.import_module("lib.pipeline.collect")
            pipeline_run._preflight_guards(normalized_ticker)
            previous_loader = load_skill_previous if route_mode == "skill" else self._pipeline_previous
            previous = previous_loader(
                normalized_ticker,
                raw_previous=raw_previous,
                resume=resume,
            )
            collection_scope = (
                nullcontext()
                if parallel_scope_active
                else _pipeline_symbol_collection_scope(
                    pipeline_collect,
                    cache_root=self.cache_root,
                    policy=contest_policy,
                    timeout_overrides=process_timeout_overrides,
                    native_skill_inputs=route_mode == "skill",
                    cancellation=cancellation,
                )
            )
            with collection_scope:
                if route_mode == "skill":
                    raw = skill_schedule.collect(
                        normalized_ticker, previous=previous,
                        max_workers=max(int(max_workers), 1),
                        call_source=skill_schedule.ProcessSourceBoundary(
                            cancellation=cancellation, ticker=normalized_ticker,
                        ),
                    )
                else:
                    collected = pipeline_collect.collect(
                        normalized_ticker, raw_previous=previous,
                        max_workers=max(int(max_workers), 1),
                    )
                    if not isinstance(collected, dict):
                        raise TypeError(
                            "UZI pipeline collect returned "
                            f"{type(collected).__name__}, expected dict"
                        )
                    raw = self._assemble_pipeline_raw(normalized_ticker, collected)
            self._write_native_raw(raw)
            return {
                **raw,
                "_uzi_execution": {
                    "lane": "skill_main_process" if route_mode == "skill" else "pipeline",
                    "fallback_reason": None,
                    **({"input_contract": SKILL_ENVELOPE_VERSION} if route_mode == "skill" else {}),
                    **({"search_budget": raw["_uzi_search_budget"]} if "_uzi_search_budget" in raw else {}),
                },
            }
        except Exception as exc:
            # Keep route diagnostics useful without persisting provider URLs,
            # credentials or other exception text into report artifacts.
            fallback_reason = type(exc).__name__
            if route_mode == "skill":
                # Data-center retries are explicit and slot-scoped. A process
                # orchestration failure must not trigger an unbounded stock rerun.
                raise
            if route_mode == "multi":
                # Pinned versus_runner/portfolio_runner do not retry legacy.
                # They only reuse a *complete* report cache (raw + synthesis),
                # not a raw_data file by itself.  This collection adapter cannot
                # prove that completeness, so it surfaces the symbol failure;
                # the multi-symbol composer then skips it exactly as upstream.
                raise
            raw = self._collect_symbol_legacy(
                normalized_ticker,
                max_workers=max_workers,
                resume=resume,
                contest_policy=contest_policy,
                contest_policy_scoped=parallel_scope_active,
            )
            return {
                **raw,
                "_uzi_execution": {
                    "lane": "legacy_fallback",
                    "fallback_reason": fallback_reason,
                },
            }

    @contextmanager
    def parallel_symbol_collection_scope(
        self,
        *,
        options: dict[str, Any] | None = None,
        cancellation: Any = None,
    ):
        """Install request-global UZI patches once for parallel symbol threads.

        ``collect_symbol`` normally scopes two module-global wrappers around one
        pipeline invocation. Applying those wrappers independently from worker
        threads would either serialize all symbols or deadlock against the
        request's profile lock. This scope installs the identical policy and
        timeout wrappers once on the coordinating thread, then returns an
        opaque option token that lets workers reuse them safely.

        Mini-racer jobs remain process-isolated by UZI and are additionally
        serialized across symbol pipelines so their shared crash sentinel
        cannot be armed or cleared concurrently.
        """

        normalized_options = dict(options or {})
        process_timeout_overrides = dict(
            normalized_options.get(
                "cognitrade_pipeline_fetcher_timeout_overrides"
            )
            or {}
        )
        contest_policy = dict(
            normalized_options.get("cognitrade_xueqiu_policy") or {}
        )
        native_skill_inputs = normalized_options.get("cognitrade_root_route_mode") == "skill"
        pipeline_collect = importlib.import_module("lib.pipeline.collect")
        contests = importlib.import_module("fetch_contests")
        with (
            _pipeline_process_cache_scope(
                pipeline_collect, cache_root=self.cache_root,
                cancellation=cancellation if native_skill_inputs else None,
            ),
            _pipeline_process_job_timeout_scope(
                pipeline_collect,
                overrides=process_timeout_overrides,
            ),
            _pipeline_contests_policy_scope(
                pipeline_collect,
                policy=contest_policy,
                native_skill_inputs=native_skill_inputs,
            ),
            _pipeline_mini_racer_serial_scope(
                pipeline_collect,
                cancellation=cancellation,
            ),
            _contests_policy_scope(contests, policy=contest_policy),
            skill_envelope_scope(pipeline_collect, enabled=native_skill_inputs),
            _pipeline_source_priority_scope(pipeline_collect, enabled=not native_skill_inputs),
        ):
            yield {
                **normalized_options,
                _PARALLEL_SYMBOL_SCOPE_OPTION: _PARALLEL_SYMBOL_SCOPE_TOKEN,
                _PARALLEL_CANCELLATION_OPTION: cancellation,
            }

    def _pipeline_previous(
        self,
        ticker: str,
        *,
        raw_previous: dict[str, Any] | None,
        resume: bool,
    ) -> dict[str, Any]:
        # The v3 pipeline receives resume as a function argument. The
        # process-wide UZI_NO_RESUME switch belongs to the legacy
        # collect_raw_data path; pinned versus/portfolio always resume.
        if not resume:
            return {}
        if isinstance(raw_previous, dict):
            return raw_previous
        cache = importlib.import_module("lib.cache")
        market_router = importlib.import_module("lib.market_router")
        try:
            cache_ticker = market_router.parse_ticker(ticker).full
        except Exception:
            cache_ticker = ticker
        try:
            # Pinned ``lib.pipeline.run._load_cache`` treats a missing or
            # malformed raw_data.json as an empty resume candidate.  A cache
            # parse failure is not a pipeline-orchestrator failure and must
            # therefore never select the legacy lane.
            previous = cache.read_task_output(cache_ticker, "raw_data")
        except Exception:
            previous = {}
        return previous if isinstance(previous, dict) else {}

    def _assemble_skill_raw(self, ticker, collected, *, fetched_at, previous=None):
        """SKILL business envelope plus separately retained bonus diagnostics.

        The process scheduler and its budgets remain host-owned. Its adapter
        bookkeeping is not a native numbered research dimension.
        """
        from .skill_envelope import BONUS_FIELDS, BONUS_RESULT_PREFIX

        native = importlib.import_module("run_real_test")
        router = importlib.import_module("lib.market_router")
        core = {key for _, key, _ in native.FETCHER_MAP}
        basic = collected.get("0_basic") or {}
        resolved = (basic.get("data") or {}).get("ticker") or basic.get("ticker") or ticker
        try:
            initial_market = router.parse_ticker(ticker).market
        except Exception:
            initial_market = "A"
        cached_market = (previous or {}).get("market")
        if cached_market in {"A", "H", "U"}:
            initial_market = cached_market
        market = basic.get("market")
        return {
            "ticker": resolved,
            "market": market if market in {"A", "H", "U"} else initial_market,
            "fetched_at": fetched_at,
            "dimensions": {key: value for key, value in collected.items() if key in core and isinstance(value, dict)},
            **{field: collected[field] for field in BONUS_FIELDS.values() if field in collected},
            "_uzi_bonus_results": {field: collected[BONUS_RESULT_PREFIX + field]
                                   for field in BONUS_FIELDS.values() if BONUS_RESULT_PREFIX + field in collected},
        }

    def _assemble_pipeline_raw(
        self,
        ticker: str,
        collected: dict[str, Any],
    ) -> dict[str, Any]:
        market_router = importlib.import_module("lib.market_router")
        ticker_info = market_router.parse_ticker(ticker)
        basic = collected.get("0_basic")
        basic_market = basic.get("market") if isinstance(basic, dict) else None
        dimensions = {
            key: value
            for key, value in collected.items()
            if key not in {"fund_managers", "similar_stocks"}
            and isinstance(value, dict)
        }
        raw: dict[str, Any] = {
            "ticker": ticker,
            "market": basic_market
            if basic_market in {"A", "H", "U"}
            else ticker_info.market,
            "code": ticker_info.code,
            "full": ticker_info.full,
            "dimensions": dimensions,
        }
        for key in ("fund_managers", "similar_stocks"):
            if key in collected:
                raw[key] = collected[key]
        return raw

    def _write_native_raw(self, raw: dict[str, Any]) -> None:
        if self.source_policy_key:
            raw["_uzi_source_policy"] = self.source_policy_key
        cache = importlib.import_module("lib.cache")
        cache_ticker = str(raw.get("full") or raw.get("ticker") or "").strip()
        if cache_ticker:
            try:
                # Upstream's pipeline cache write is best-effort and must not
                # turn a successful pipeline collection into a legacy retry.
                cache.write_task_output(cache_ticker, "raw_data", raw)
            except Exception:
                pass

    def _collect_symbol_legacy(
        self,
        ticker: str,
        *,
        max_workers: int,
        resume: bool,
        contest_policy: dict[str, Any],
        contest_policy_scoped: bool = False,
    ) -> dict[str, Any]:
        run_real_test = importlib.import_module("run_real_test")
        contests = importlib.import_module("fetch_contests")
        resolved_ticker = self._resolve_legacy_equity_ticker(ticker)
        policy_scope = (
            nullcontext()
            if contest_policy_scoped
            else _contests_policy_scope(contests, policy=contest_policy)
        )
        with policy_scope:
            raw = legacy_collection_with_priority(
                run_real_test, resolved_ticker,
                max_workers=max(int(max_workers), 1),
                resume=resume,
            )
        if not isinstance(raw, dict):
            raise TypeError(
                "UZI legacy collect_raw_data returned "
                f"{type(raw).__name__}, expected dict"
            )
        if self.source_policy_key:
            self._write_native_raw(raw)
        return raw

    def _resolve_legacy_equity_ticker(self, ticker: str) -> str:
        """Preserve stage1's target semantics without embedding its CLI/report work.

        Agent OS owns interactive candidate confirmation and fund routing, but a
        preflight fallback must never continue to score an ETF/LOF/fund/bond as
        an individual company.  Name resolution and security classification are
        the pinned stage1 primitives; only the CLI prompts and report side
        effects remain outside this collection adapter.
        """

        market_router = importlib.import_module("lib.market_router")
        if market_router.is_chinese_name(ticker):
            data_sources = importlib.import_module("lib.data_sources")
            resolved = data_sources.resolve_chinese_name_rich(ticker)
            ticker_info = resolved.get("resolved") if isinstance(resolved, dict) else None
            if ticker_info is None:
                raise ValueError("UZI target name could not be resolved uniquely")
        else:
            ticker_info = market_router.parse_ticker(ticker)

        if ticker_info.market == "A":
            security_type = market_router.classify_security_type(ticker_info.code)
            if security_type in {"etf", "lof", "mutual_fund", "convertible_bond"}:
                raise ValueError(f"UZI target is not an individual stock: {security_type}")
        return ticker_info.full

    def _initialize_import_boundary(self) -> None:
        with _IMPORT_LOCK:
            if self.scripts_root not in _INITIALIZED_ROOTS:
                scripts_path = str(self.scripts_root)
                if scripts_path not in sys.path:
                    sys.path.insert(0, scripts_path)
                _INITIALIZED_ROOTS.add(self.scripts_root)
            cache = importlib.import_module("lib.cache")
            cache.CACHE_ROOT = self.cache_root
            from research_system.adapters.vendors.uzi_search_cache import install_native_search_cache_identity
            install_native_search_cache_identity()
            install_native_provider_priority()
            install_native_industry_priority()


@contextmanager
def uzi_snapshot_scoring_scope():
    """Keep pinned UZI scoring on the already-collected snapshot.

    UZI 3.9.4's style detector calls ``detect_quant_signal`` while generating
    the synthesis.  When the snapshot has fewer than 20 fund-manager rows that
    helper silently starts a new AkShare collection.  That makes an otherwise
    deterministic scoring command depend on an unbounded network request and
    can stall Linux workers inside AkShare pagination.

    Cognitrade owns data collection before this boundary, so temporarily make
    AkShare unavailable to that optional fallback.  The vendored scoring code
    and its returned object shape remain unchanged, and the module global is
    restored before releasing the process-wide UZI lock.
    """

    with UZI_ENVIRONMENT_LOCK:
        quant_signal = importlib.import_module("lib.quant_signal")
        previous_akshare = quant_signal.ak
        try:
            quant_signal.ak = None
            yield
        finally:
            quant_signal.ak = previous_akshare


def _collect_contests_with_policy(module: Any, *, ticker: str, policy: dict[str, Any]) -> dict[str, Any]:
    """Run the pinned contests fetcher without bypassing Cognitrade's source gate.

    Only the Xueqiu branch is wrapped. The upstream function, public Taoguba /
    10jqka / DPS sources and the returned UZI object shape remain unchanged.
    """

    with _contests_policy_scope(module, policy=policy):
        return module.main(ticker)


def _run_pipeline_contest_job(
    dim_key: str,
    ticker: Any,
    raw_context: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    *,
    native_skill_inputs: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Run only the contest job with its request-local policy in the child."""

    pipeline_collect = importlib.import_module("lib.pipeline.collect")
    contests = importlib.import_module("fetch_contests")
    with _contests_policy_scope(contests, policy=dict(policy or {})):
        if native_skill_inputs:
            from .skill_envelope import run_skill_fetcher_job

            return run_skill_fetcher_job(dim_key, ticker, raw_context)
        return run_pipeline_dimension(
            pipeline_collect._run_fetcher_job, dim_key, ticker, raw_context,
        )


def _mini_racer_sentinel_path() -> Path:
    run_real_test = importlib.import_module("run_real_test")
    return Path(run_real_test._MINI_RACER_SENTINEL)


def _arm_owned_mini_racer_sentinel(module_name: str, owner_token: str) -> None:
    """Write a marker that the host can recover after an intentional kill."""

    try:
        sentinel = _mini_racer_sentinel_path()
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(
            "|".join(
                (
                    str(time.time()),
                    str(module_name),
                    f"{_MINI_RACER_SENTINEL_OWNER_PREFIX}{owner_token}",
                )
            )
            + "\n",
            encoding="utf-8",
        )
    except (ImportError, OSError):
        # Match pinned UZI's fail-open marker write. The fetcher still runs;
        # the process boundary remains the hard-crash containment mechanism.
        return


def _run_pipeline_owned_mini_racer_job(
    target: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    owner_token: str,
) -> Any:
    """Run one pinned job while tagging only the sentinel it arms."""

    run_real_test = importlib.import_module("run_real_test")
    original_arm = run_real_test._arm_mini_racer_sentinel

    def owned_arm(module_name: str) -> None:
        _arm_owned_mini_racer_sentinel(module_name, owner_token)

    run_real_test._arm_mini_racer_sentinel = owned_arm
    try:
        return target(*args, **kwargs)
    finally:
        run_real_test._arm_mini_racer_sentinel = original_arm


def _recover_timed_out_mini_racer_sentinel(owner_token: str) -> bool:
    """Remove only the marker owned by a worker the host intentionally killed.

    Pipe failures and other abnormal worker exits do not call this function, so
    a genuine V8 crash keeps the pinned UZI fail-safe sentinel in place. An
    exact owner check also prevents one concurrent/native UZI caller from
    clearing another caller's marker.
    """

    sentinel = _mini_racer_sentinel_path()
    expected_owner = f"{_MINI_RACER_SENTINEL_OWNER_PREFIX}{owner_token}"
    try:
        before = sentinel.stat()
        fields = sentinel.read_text(encoding="utf-8").strip().split("|")
        after = sentinel.stat()
        if len(fields) != 3 or fields[2] != expected_owner:
            return False
        if (
            before.st_ino != after.st_ino
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size
        ):
            return False
        sentinel.unlink()
        return True
    except (FileNotFoundError, OSError, UnicodeError):
        return False


@contextmanager
def _pipeline_symbol_collection_scope(
    module: Any,
    *,
    cache_root: Path,
    policy: dict[str, Any],
    timeout_overrides: dict[str, float],
    native_skill_inputs: bool = False,
    cancellation: Any = None,
):
    """Install the single-symbol wrappers in a consistent lock order."""

    # Always take UZI_ENVIRONMENT_LOCK before _CONTEST_POLICY_LOCK. The public
    # collection entrypoint already owns the environment lock while applying a
    # profile, and this order prevents a direct runtime caller from creating a
    # lock inversion with that request.
    with (
        _pipeline_process_cache_scope(
            module, cache_root=cache_root,
            cancellation=cancellation if native_skill_inputs else None,
        ),
        _pipeline_process_job_timeout_scope(
            module,
            overrides=timeout_overrides,
        ),
        _pipeline_contests_policy_scope(module, policy=policy, native_skill_inputs=native_skill_inputs),
        _pipeline_mini_racer_serial_scope(module, cancellation=cancellation),
        skill_envelope_scope(module, enabled=native_skill_inputs),
        _pipeline_source_priority_scope(module, enabled=not native_skill_inputs),
    ):
        yield


@contextmanager
def _pipeline_source_priority_scope(module: Any, *, enabled: bool = True):
    """Wrap native process leaves before cache, policy and timeout transport."""
    if not enabled:
        yield
        return
    original_runner = module.run_process_jobs
    cached_basic_by_ticker: dict[str, dict[str, Any]] = {}

    def runner(jobs, *, max_workers, overall_timeout):
        wrapped_jobs = []
        for job in jobs:
            if job.target is module._run_fetcher_job and job.key != "19_contests":
                # Wave 2 jobs invoke _run_fetcher_job(dim_key, ticker) without raw_context.
                # Forward Wave 1's 0_basic so Wave 2 enrichers and native fallbacks (such as
                # 18_trap, 15_events, 8_materials, similar_stocks) reuse 0_basic instead of
                # triggering a 59-page (~160s) full-market spot scan.
                ticker_key = str(job.args[1]) if len(job.args) >= 2 else ""
                cached_basic = cached_basic_by_ticker.get(ticker_key) if len(job.args) == 2 else None
                wrapped_kwargs = dict(job.kwargs)
                if cached_basic is not None:
                    wrapped_kwargs["cached_basic"] = cached_basic
                wrapped_jobs.append(replace(
                    job, target=run_pipeline_dimension,
                    args=(job.target, *job.args), kwargs=wrapped_kwargs,
                ))
            else:
                wrapped_jobs.append(job)
        outcomes = original_runner(wrapped_jobs, max_workers=max_workers, overall_timeout=overall_timeout)
        for outcome in outcomes:
            if getattr(outcome, "key", None) == "0_basic" and not getattr(outcome, "error", None):
                val = getattr(outcome, "value", None)
                if isinstance(val, tuple) and len(val) >= 2 and isinstance(val[1], dict):
                    basic_dict = val[1]
                    for job in jobs:
                        if job.key == "0_basic" and len(job.args) >= 2:
                            cached_basic_by_ticker[str(job.args[1])] = basic_dict
                    t_key = str(basic_dict.get("ticker") or "")
                    if t_key:
                        cached_basic_by_ticker[t_key] = basic_dict
        return outcomes

    module.run_process_jobs = runner
    try:
        yield
    finally:
        module.run_process_jobs = original_runner


@contextmanager
def _pipeline_mini_racer_serial_scope(module: Any, *, cancellation: Any = None):
    """Serialize mini-racer process jobs across concurrent symbol pipelines.

    UZI's scheduler already serializes these jobs inside one symbol. A
    multi-symbol request adds several schedulers in parallel, however, and all
    of their child processes share one crash-sentinel path. Split only the
    mini-racer jobs out of each wave and admit them through one host lock. Lock
    queueing is host orchestration time, not provider execution time, so every
    admitted group retains its original UZI wave budget.
    """

    original_runner = module.run_process_jobs

    def controlled_runner(jobs, *, max_workers, overall_timeout):
        jobs = list(jobs)
        mini_racer_jobs = [
            job for job in jobs if getattr(job, "serial_group", None) == "mini_racer"
        ]
        if not mini_racer_jobs:
            return original_runner(
                jobs,
                max_workers=max_workers,
                overall_timeout=overall_timeout,
            )

        regular_jobs = [job for job in jobs if job not in mini_racer_jobs]
        outcomes = (
            original_runner(
                regular_jobs,
                max_workers=max_workers,
                overall_timeout=overall_timeout,
            )
            if regular_jobs
            else []
        )
        acquired = False
        while not acquired and not (
            cancellation is not None and cancellation.is_set()
        ):
            acquired = _PIPELINE_MINI_RACER_LOCK.acquire(timeout=0.1)
        if not acquired:
            outcomes.extend(
                module.ProcessOutcome(
                    key=job.key,
                    error="cancelled before mini-racer start",
                )
                for job in mini_racer_jobs
            )
            return outcomes
        try:
            if cancellation is not None and cancellation.is_set():
                outcomes.extend(
                    module.ProcessOutcome(
                        key=job.key,
                        error="cancelled before mini-racer start",
                    )
                    for job in mini_racer_jobs
                )
            else:
                mini_started = time.monotonic()
                for index, job in enumerate(mini_racer_jobs):
                    if cancellation is not None and cancellation.is_set():
                        outcomes.extend(
                            module.ProcessOutcome(
                                key=pending_job.key,
                                error="cancelled before mini-racer start",
                            )
                            for pending_job in mini_racer_jobs[index:]
                        )
                        break
                    remaining = float(overall_timeout) - (
                        time.monotonic() - mini_started
                    )
                    if remaining <= 0:
                        outcomes.extend(
                            module.ProcessOutcome(
                                key=pending_job.key,
                                error="overall timeout before mini-racer start",
                                timed_out=True,
                            )
                            for pending_job in mini_racer_jobs[index:]
                        )
                        break

                    owner_token = uuid.uuid4().hex
                    owned_job = replace(
                        job,
                        target=_run_pipeline_owned_mini_racer_job,
                        args=(job.target, job.args, job.kwargs, owner_token),
                        kwargs={},
                    )
                    job_outcomes = original_runner(
                        [owned_job],
                        max_workers=1,
                        overall_timeout=remaining,
                    )
                    for outcome in job_outcomes:
                        if outcome.timed_out:
                            _recover_timed_out_mini_racer_sentinel(owner_token)
                    outcomes.extend(job_outcomes)
        finally:
            _PIPELINE_MINI_RACER_LOCK.release()
        return outcomes

    module.run_process_jobs = controlled_runner
    try:
        yield
    finally:
        module.run_process_jobs = original_runner


@contextmanager
def _pipeline_contests_policy_scope(
    module: Any, *, policy: dict[str, Any], native_skill_inputs: bool = False,
):
    """Transport the request-local source policy into spawn workers."""

    enabled = bool(policy.get("enabled")) and bool(
        str(policy.get("cookie") or "").strip()
    )
    child_policy = {
        "enabled": enabled,
        "cookie": str(policy.get("cookie") or "").strip() if enabled else None,
    }
    original_runner = module.run_process_jobs

    def controlled_runner(jobs, *, max_workers, overall_timeout):
        scoped_jobs = [
            replace(
                job,
                target=_run_pipeline_contest_job,
                args=(
                    job.args[0],
                    job.args[1],
                    job.args[2] if len(job.args) > 2 else None,
                    child_policy,
                ),
                kwargs={**job.kwargs, "native_skill_inputs": True} if native_skill_inputs else job.kwargs,
            )
            if job.key == "19_contests"
            else job
            for job in jobs
        ]
        return original_runner(
            scoped_jobs,
            max_workers=max_workers,
            overall_timeout=overall_timeout,
        )

    with _CONTEST_POLICY_LOCK:
        module.run_process_jobs = controlled_runner
        try:
            yield
        finally:
            module.run_process_jobs = original_runner


@contextmanager
def _contests_policy_scope(module: Any, *, policy: dict[str, Any]):
    """Scope Cognitrade's Xueqiu gate around the pinned contests call.

    The policy defaults to disabled.  The rest of ``fetch_contests`` and its
    public sources execute unchanged.
    """

    enabled = bool(policy.get("enabled"))
    cookie = str(policy.get("cookie") or "").strip()
    enabled = enabled and bool(cookie)
    original_fetch = module.fetch_xueqiu_cubes
    original_cached = module.cached

    def controlled_fetch(ticker_info: Any, limit: int = 50):
        if not enabled:
            return [], {
                "http_status": None,
                "source": "cognitrade_policy_disabled",
                "login_required": True,
                "policy_status": "sensitive_source_disabled",
            }
        session = module.requests.Session()
        session.headers.update(
            {
                "User-Agent": module.UA,
                "Referer": "https://xueqiu.com/",
                "Cookie": cookie,
            }
        )
        symbol = module._xq_symbol(ticker_info)
        url = (
            "https://xueqiu.com/query/v1/search/cube/stock.json"
            f"?q={symbol}&count={limit}&page=1"
        )
        meta = {
            "http_status": None,
            "source": "cognitrade_authenticated_http",
            "login_required": False,
            "policy_status": "sensitive_source_enabled",
        }
        try:
            response = session.get(url, timeout=15)
            meta["http_status"] = response.status_code
            if response.status_code == 200:
                payload = response.json()
                cubes = payload.get("list") or payload.get("cubes") or []
                normalized = module._normalize_cubes(cubes)
                if normalized:
                    return normalized, meta
            if response.status_code in (400, 401, 403):
                meta["login_required"] = True
        except Exception as exc:
            meta["http_error_type"] = exc.__class__.__name__
        return [], meta

    def policy_cached(
        cache_ticker: str,
        key: str,
        fetch_fn: Callable[[], Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if str(key).startswith("xq_cubes__"):
            # Never reuse or persist authenticated Xueqiu observations across
            # policy/cookie states. Public contest-source caches are untouched.
            return fetch_fn()
        return original_cached(cache_ticker, key, fetch_fn, *args, **kwargs)

    with _CONTEST_POLICY_LOCK:
        module.fetch_xueqiu_cubes = controlled_fetch
        module.cached = policy_cached
        try:
            yield
        finally:
            module.fetch_xueqiu_cubes = original_fetch
            module.cached = original_cached


def verify_vendored_uzi_integrity() -> dict[str, Any]:
    root = Path(__file__).resolve().parent
    scripts = root / "scripts"
    command_ids = tuple(sorted(path.stem for path in (root / "commands").glob("*.md")))
    missing_fetchers = [
        fetcher_id
        for fetcher_id, spec in _FETCHERS.items()
        if not (scripts / f"{spec.module}.py").is_file()
    ]
    template = root / "assets" / "report-template.html"
    template_sha256 = hashlib.sha256(template.read_bytes()).hexdigest() if template.is_file() else None
    report_renderer_sha256 = {
        relative_path: (
            hashlib.sha256((scripts / relative_path).read_bytes()).hexdigest()
            if (scripts / relative_path).is_file()
            else None
        )
        for relative_path in UZI_REPORT_RENDERER_SHA256
    }
    report_renderer_matches = report_renderer_sha256 == UZI_REPORT_RENDERER_SHA256
    python_paths = sorted(
        path
        for path in scripts.rglob("*.py")
        if "tests" not in path.parts and path.relative_to(scripts).as_posix() != "__init__.py"
    )
    python_tree = hashlib.sha256()
    for path in python_paths:
        python_tree.update(path.relative_to(scripts).as_posix().encode("utf-8"))
        python_tree.update(b"\0")
        python_tree.update(path.read_bytes())
        python_tree.update(b"\0")
    command_tree = hashlib.sha256()
    for path in sorted((root / "commands").glob("*.md")):
        command_tree.update(path.name.encode("utf-8"))
        command_tree.update(b"\0")
        command_tree.update(path.read_bytes())
        command_tree.update(b"\0")
    python_tree_sha256 = python_tree.hexdigest()
    command_tree_sha256 = command_tree.hexdigest()
    analyst_paths = [
        root / "skill" / "SKILL.md",
        root / "agents" / "investor-panel.md",
        root / "assets" / "data-contracts.md",
        root / "assets" / "disclaimer.md",
        root / "assets" / "quality-checklist.md",
        *(root / "skill" / "references").rglob("*"),
        *(root / "skill" / "personas").rglob("*"),
        *(root / "assets" / "avatars").rglob("*"),
    ]
    analyst_paths = sorted(path for path in analyst_paths if path.is_file())
    analyst_tree = hashlib.sha256()
    for path in analyst_paths:
        analyst_tree.update(path.relative_to(root).as_posix().encode("utf-8"))
        analyst_tree.update(b"\0")
        analyst_tree.update(path.read_bytes())
        analyst_tree.update(b"\0")
    analyst_tree_sha256 = analyst_tree.hexdigest()
    standalone_skill_paths = [*(root / "skills").rglob("*")]
    standalone_skill_paths = sorted(
        path for path in standalone_skill_paths if path.is_file()
    )
    standalone_skill_tree = hashlib.sha256()
    for path in standalone_skill_paths:
        standalone_skill_tree.update(path.relative_to(root).as_posix().encode("utf-8"))
        standalone_skill_tree.update(b"\0")
        standalone_skill_tree.update(path.read_bytes())
        standalone_skill_tree.update(b"\0")
    standalone_skill_tree_sha256 = standalone_skill_tree.hexdigest()
    return {
        "source_commit": UZI_SOURCE_COMMIT,
        "report_source_commit": UZI_REPORT_SOURCE_COMMIT,
        "report_version": UZI_REPORT_VERSION,
        "fetcher_count": len(_FETCHERS),
        "missing_fetchers": missing_fetchers,
        "command_count": len(command_ids),
        "command_ids_match": set(command_ids) == set(UZI_COMMAND_IDS),
        "python_file_count": len(python_paths),
        "python_tree_sha256": python_tree_sha256,
        "python_tree_matches": python_tree_sha256 == UZI_PURE_PYTHON_TREE_SHA256,
        "command_tree_sha256": command_tree_sha256,
        "command_tree_matches": command_tree_sha256 == UZI_COMMAND_TREE_SHA256,
        "report_template_sha256": template_sha256,
        "report_template_matches": template_sha256 == UZI_REPORT_TEMPLATE_SHA256,
        "report_renderer_sha256": report_renderer_sha256,
        "report_renderer_matches": report_renderer_matches,
        "analyst_asset_file_count": len(analyst_paths),
        "analyst_asset_tree_sha256": analyst_tree_sha256,
        "analyst_asset_tree_matches": analyst_tree_sha256 == UZI_ANALYST_ASSET_TREE_SHA256,
        "standalone_skill_file_count": len(standalone_skill_paths),
        "standalone_skill_tree_sha256": standalone_skill_tree_sha256,
        "standalone_skill_tree_matches": (
            standalone_skill_tree_sha256 == UZI_STANDALONE_SKILL_TREE_SHA256
        ),
        "valid": not missing_fetchers
        and set(command_ids) == set(UZI_COMMAND_IDS)
        and python_tree_sha256 == UZI_PURE_PYTHON_TREE_SHA256
        and command_tree_sha256 == UZI_COMMAND_TREE_SHA256
        and template_sha256 == UZI_REPORT_TEMPLATE_SHA256
        and report_renderer_matches
        and analyst_tree_sha256 == UZI_ANALYST_ASSET_TREE_SHA256
        and standalone_skill_tree_sha256 == UZI_STANDALONE_SKILL_TREE_SHA256,
    }


__all__ = [
    "UZI_COMMAND_IDS",
    "UZI_COMMAND_TREE_SHA256",
    "UZI_ANALYST_ASSET_TREE_SHA256",
    "UZI_FETCHER_IDS",
    "UZI_ENVIRONMENT_LOCK",
    "UZI_PURE_PYTHON_TREE_SHA256",
    "UZI_REPORT_RENDERER_SHA256",
    "UZI_REPORT_SOURCE_COMMIT",
    "UZI_REPORT_TEMPLATE_SHA256",
    "UZI_REPORT_VERSION",
    "UZI_SOURCE_COMMIT",
    "UZI_STANDALONE_SKILL_TREE_SHA256",
    "Uzi392FetcherRuntime",
    "uzi_snapshot_scoring_scope",
    "verify_vendored_uzi_integrity",
]
