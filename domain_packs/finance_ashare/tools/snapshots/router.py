"""Dispatch native symbol pipelines and restore the requested stock order."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Any, Literal, NamedTuple, Protocol, TypedDict, Unpack

from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.uzi_request_timeout import (
    uzi_request_timeout_scope,
)
from research_system.common.records import parse_required_record
from research_system.runtime.event_store import record_runtime_failure

from ..security_master import AShareSecurityMaster
from . import UZI_FETCHER_BY_SNAPSHOT_TYPE
from .cache import SnapshotResults
from .fetch import build_fetcher_failure, project_uzi_symbol_snapshot
from .quality import normalize_json_value

_DEFAULT_SYMBOL_WORKERS = 5
_MAX_SYMBOL_WORKERS = 5


class Cancellation(Protocol):
    def is_set(self) -> bool: ...


class SymbolRuntime(Protocol):
    def parallel_symbol_collection_scope(
        self,
        *,
        options: dict[str, object],
        cancellation: Cancellation | None,
    ) -> AbstractContextManager[dict[str, object]]: ...

    def collect_symbol(
        self,
        *,
        ticker: str,
        max_workers: int,
        resume: bool,
        options: dict[str, object],
    ) -> object: ...


ProgressCallback = Callable[[dict[str, object]], None]
SymbolResult = Mapping[str, object] | Exception | None


def select_symbol_workers(max_workers: int | None, size: int) -> int:
    # The native fetcher pool lives inside each of at most five stock pipelines.
    requested = (
        _DEFAULT_SYMBOL_WORKERS if max_workers is None else max(int(max_workers), 1)
    )
    return min(requested, _MAX_SYMBOL_WORKERS, max(size, 1))


def is_cancelled(cancellation: Cancellation | None) -> bool:
    return bool(cancellation is not None and cancellation.is_set())


def _parse_symbol_result(raw: object) -> Mapping[str, object]:
    result = parse_required_record(normalize_json_value(raw), lambda: TypeError("UZI symbol collection must normalize to an object"))
    return result


@dataclass(frozen=True)
class RootRoute:
    runtime: SymbolRuntime
    query: str
    mode: str
    no_resume: bool
    fetch_workers: int
    symbol_types: list[str]
    native_types: list[str]
    cancellation: Cancellation | None
    progress: ProgressCallback | None
    collect_host: Callable[[str, str], dict[str, object]]

    def _collect_symbol(self, symbol: str, options: dict[str, object]) -> SymbolResult:
        if is_cancelled(self.cancellation):
            return None
        try:
            with uzi_request_timeout_scope():
                raw = self.runtime.collect_symbol(
                    ticker=symbol,
                    max_workers=self.fetch_workers,
                    # Multi-stock runners always use their own resume policy.
                    resume=not self.no_resume
                    if self.mode in {"single", "skill"}
                    else True,
                    options=options,
                )
            result = _parse_symbol_result(raw)
        except Exception as exc:  # noqa: BLE001 - Each native symbol has its own failure snapshot.
            record_runtime_failure("snapshots.symbol_route", exc)
            return exc
        else:
            return result

    def _project_symbol(
        self,
        symbol: str,
        result: Mapping[str, object] | Exception,
    ) -> list[dict[str, object]]:
        rows = []
        for kind in self.symbol_types:
            if kind not in self.native_types:
                row = self.collect_host(symbol, kind)
            elif isinstance(result, Exception):
                row = build_fetcher_failure(
                    query=self.query,
                    symbol=symbol,
                    snapshot_type=kind,
                    exc=result,
                    symbol_route_failed=self.mode == "multi",
                )
            else:
                row = project_uzi_symbol_snapshot(
                    query=self.query,
                    requested_symbol=symbol,
                    snapshot_type=kind,
                    symbol_result=result,
                )
            rows.append(row)
        return rows

    def collect(
        self,
        symbols: list[str],
        max_workers: int | None,
        options: dict[str, object],
    ) -> list[dict[str, object]]:
        workers = select_symbol_workers(max_workers, len(symbols))
        if not symbols or is_cancelled(self.cancellation):
            return []
        # Install global runtime hooks once, before any worker starts collecting.
        with (
            self.runtime.parallel_symbol_collection_scope(
                options=options,
                cancellation=self.cancellation,
            ) as scoped,
            ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="uzi-symbol"
            ) as pool,
        ):
            results = self._collect_in_order(pool, symbols, workers, scoped)
        return [row for index in sorted(results) for row in results[index]]

    def _emit_progress(self, phase: str, kind: str, completed: int, total: int) -> None:
        if self.progress is not None:
            self.progress(
                {
                    "phase": phase,
                    "snapshot_type": kind,
                    "completed": completed,
                    "total": total,
                }
            )

    def _collect_in_order(
        self,
        pool: ThreadPoolExecutor,
        symbols: list[str],
        workers: int,
        options: dict[str, object],
    ) -> dict[int, list[dict[str, object]]]:
        results: dict[int, list[dict[str, object]]] = {}
        inflight: dict[Future[SymbolResult], int] = {}
        next_index = 0
        completed = 0
        total = len(symbols) * len(self.symbol_types)

        def submit_available() -> None:
            nonlocal next_index
            while (
                not is_cancelled(self.cancellation)
                and next_index < len(symbols)
                and len(inflight) < workers
            ):
                self._emit_progress(
                    "collecting", self.native_types[0], completed, total
                )
                future = pool.submit(self._collect_symbol, symbols[next_index], options)
                inflight[future] = next_index
                next_index += 1

        submit_available()
        while inflight:
            done, _ = wait(inflight, timeout=0.1, return_when=FIRST_COMPLETED)
            if not done:
                if is_cancelled(self.cancellation):
                    for future in inflight:
                        future.cancel()
                continue
            for future in sorted(done, key=inflight.__getitem__):
                index = inflight.pop(future)
                if future.cancelled():
                    continue
                result = future.result()
                if result is None:
                    continue
                rows = self._project_symbol(symbols[index], result)
                results[index] = rows
                for row in rows:
                    completed += 1
                    self._emit_progress(
                        "completed",
                        str(row.get("snapshot_type") or ""),
                        completed,
                        total,
                    )
            submit_available()
        return results


class CollectionScope(TypedDict):
    query: str
    symbols: list[str]
    snapshot_types: tuple[str, ...]
    sector: str | None
    cancellation: Cancellation | None
    cache_root: Path | None
    research_profile: str | None
    max_workers: int | None
    provider_registry: VendorProviderRegistry | None
    progress_callback: ProgressCallback | None


class ScopedRequest(CollectionScope):
    as_of_date: date | None
    cutoff_at: datetime | None
    fixed_basic_by_symbol: Mapping[str, dict[str, object]] | None
    fixed_materials_by_symbol: Mapping[str, dict[str, object]] | None


class StockCollector(Protocol):
    def __call__(self, **kwargs: Unpack[ScopedRequest]) -> list[dict[str, object]]: ...


def _collect_scoped_symbol(
    request: ScopedRequest,
    collect: StockCollector,
    symbol: str,
    fetch_workers: int,
    progress: ProgressCallback,
) -> list[dict[str, object]]:
    basic = request["fixed_basic_by_symbol"]
    materials = request["fixed_materials_by_symbol"]
    scoped: ScopedRequest = {
        **request,
        "symbols": [symbol],
        "sector": None,
        "max_workers": fetch_workers,
        "progress_callback": progress,
        "fixed_basic_by_symbol": {symbol: basic[symbol]} if basic is not None else None,
        "fixed_materials_by_symbol": {symbol: materials[symbol]}
        if materials is not None
        else None,
    }
    return collect(**scoped)


def collect_scoped_symbols(
    request: ScopedRequest,
    collect: StockCollector,
    *,
    per_symbol_total: int,
    fetch_workers: int,
) -> list[dict[str, object]]:
    symbols = request["symbols"]
    total = per_symbol_total * len(symbols)
    workers = select_symbol_workers(request["max_workers"], len(symbols))
    lock = Lock()
    completed = [0] * len(symbols)
    progress = request["progress_callback"]

    def collect_symbol(index: int, symbol: str) -> list[dict[str, object]]:
        def emit(update: Mapping[str, Any]) -> None:
            if progress is None:
                return
            with lock:
                completed[index] = max(completed[index], int(update["completed"]))
                progress({**update, "completed": sum(completed), "total": total})

        return _collect_scoped_symbol(request, collect, symbol, fetch_workers, emit)

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="uzi-pit-symbol")
    futures = {
        pool.submit(collect_symbol, index, symbol): index
        for index, symbol in enumerate(symbols)
    }
    results: dict[int, list[dict[str, object]]] = {}
    try:
        for future in as_completed(futures):
            if is_cancelled(request["cancellation"]):
                for pending in futures:
                    pending.cancel()
                break
            results[futures[future]] = future.result()
    finally:
        # A blocked provider thread cannot extend an already expired historical deadline.
        pool.shutdown(wait=request["as_of_date"] is None, cancel_futures=True)
    return [row for index in sorted(results) for row in results[index]]


_SCREEN_BASE_TYPES = ("market", "fundamental", "notice")


def parse_unique_symbols(values: Iterable[object]) -> list[str]:
    result: dict[str, None] = {}
    for value in values:
        symbol = str(value or "").strip()
        if symbol:
            result[symbol] = None
    return list(result)


def parse_constituents(
    snapshot: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    if snapshot is None:
        return []
    source = snapshot.get("facts")
    facts = source if isinstance(source, dict) else {}
    rows = (
        facts.get("top_constituents") or facts.get("constituent_breadth_source") or []
    )
    return [dict(row) for row in rows if isinstance(row, dict)]


def parse_constituent_symbols(rows: Sequence[Mapping[str, object]]) -> list[str]:
    return parse_unique_symbols(row.get("code") or row.get("symbol") for row in rows)


def _parse_candidates(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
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


@dataclass(frozen=True)
class CandidateUniverse:
    symbols: list[str]
    rows: list[dict[str, object]]
    source: str


def select_candidates(
    *,
    intent: str,
    symbols: list[str],
    constituents: Sequence[Mapping[str, object]],
    candidate_pool_size: int,
    security_master: AShareSecurityMaster | None,
) -> CandidateUniverse:
    rows = _parse_candidates(constituents)
    source = (
        "sector_constituents" if rows else ("structured_symbols" if symbols else None)
    )
    if intent == "sector_research":
        return CandidateUniverse(
            [str(row["symbol"]) for row in rows], rows, source or "sector_unavailable"
        )
    size = max(int(candidate_pool_size), 1)
    if intent == "stock_screen":
        if rows:
            rows = rows[:size]
        else:
            master = security_master or AShareSecurityMaster()
            rows = master.candidate_universe(limit=size, supplied_symbols=symbols)
            if rows:
                source = "structured_symbols" if symbols else "ashare_liquidity_ranked"
        symbols = (
            parse_unique_symbols(row.get("symbol") for row in rows)
            if rows
            else symbols[:size]
        )
    source = source or ("structured_symbols" if symbols else "unavailable")
    return CandidateUniverse(symbols, rows, source)


def select_symbol_types(
    intent: str, requested: Sequence[str], skills: Mapping[str, object]
) -> list[str]:
    kinds = [kind for kind in requested if kind in skills]
    if intent == "sector_research":
        return []
    if intent != "stock_screen":
        return kinds
    return [kind for kind in _SCREEN_BASE_TYPES if kind in kinds] or list(
        _SCREEN_BASE_TYPES
    )


class SnapshotTask(NamedTuple):
    position: int
    symbol: str
    kind: str


SnapshotFuture = Future[dict[str, object]]
TaskSubmitter = Callable[
    [ThreadPoolExecutor, SnapshotTask, SnapshotFuture | None], SnapshotFuture
]


@dataclass(frozen=True)
class ScopedTasks:
    basic: list[SnapshotTask]
    serial: list[SnapshotTask]
    numbered: list[SnapshotTask]
    bonus: list[SnapshotTask]

    @classmethod
    def partition(
        cls,
        pending: Sequence[SnapshotTask],
        bonus_types: frozenset[str],
        serial_fetchers: frozenset[str],
    ) -> ScopedTasks:
        groups = cls([], [], [], [])
        for task in pending:
            if task.kind == "market":
                groups.basic.append(task)
            elif task.kind in bonus_types:
                groups.bonus.append(task)
            elif UZI_FETCHER_BY_SNAPSHOT_TYPE.get(task.kind) in serial_fetchers:
                groups.serial.append(task)
            else:
                groups.numbered.append(task)
        return groups


@dataclass(frozen=True)
class FetchWave:
    query: str
    timeout_seconds: float
    fetcher_timeout: Callable[[str], float]
    on_timeout: Callable[[SnapshotTask, float], dict[str, object]]
    store: Callable[[int, str, str, dict[str, object]], None]
    operation: Literal["snapshots.fetch", "snapshots.skill"]
    cancellation: Cancellation | None

    def _read_result(
        self,
        task: SnapshotTask,
        future: Future[dict[str, object]],
        operation: str,
    ) -> dict[str, object]:
        try:
            result = future.result(timeout=self.fetcher_timeout(task.kind))
        except TimeoutError:
            return self.on_timeout(task, self.fetcher_timeout(task.kind))
        except Exception as exc:  # noqa: BLE001 - A failed source cannot discard other dimensions completed in the same wave.
            record_runtime_failure(operation, exc)
            return build_fetcher_failure(
                query=self.query,
                symbol=task.symbol,
                snapshot_type=task.kind,
                exc=exc,
            )
        else:
            return result

    def _finish_expired(
        self,
        futures: Mapping[Future[dict[str, object]], SnapshotTask],
        results: Mapping[int, Mapping[str, object]],
    ) -> None:
        # A task may have finished between the wave deadline and cancellation.
        for future, task in futures.items():
            if task.position in results:
                continue
            if future.done() and not future.cancelled():
                result = self._read_result(
                    task, future, f"{self.operation}_after_deadline"
                )
            else:
                future.cancel()
                result = self.on_timeout(task, self.timeout_seconds)
            self.store(task.position, task.symbol, task.kind, result)

    def collect_results(
        self,
        futures: Mapping[Future[dict[str, object]], SnapshotTask],
        results: Mapping[int, Mapping[str, object]],
    ) -> None:
        try:
            for future in as_completed(futures, timeout=self.timeout_seconds):
                if is_cancelled(self.cancellation):
                    for pending in futures:
                        pending.cancel()
                    break
                task = futures[future]
                result = self._read_result(task, future, self.operation)
                self.store(task.position, task.symbol, task.kind, result)
        except TimeoutError:
            self._finish_expired(futures, results)

    def run(
        self,
        tasks: Sequence[SnapshotTask],
        batch: SnapshotResults,
        submit: TaskSubmitter,
        *,
        workers: int,
        wait_for_sources: bool,
    ) -> None:
        prefix = (
            "finance-snapshot-bonus"
            if self.operation == "snapshots.skill"
            else "finance-snapshot"
        )
        executor = ThreadPoolExecutor(
            max_workers=min(workers, len(tasks)), thread_name_prefix=prefix
        )
        futures: dict[SnapshotFuture, SnapshotTask] = {}
        materials: dict[str, SnapshotFuture] = {}
        # Queue every producer before futures consumers, even with one worker.
        for task in tasks:
            if task.kind == "futures":
                continue
            future = submit(executor, task, None)
            futures[future] = task
            if task.kind == "materials":
                materials[task.symbol] = future
        for task in tasks:
            if task.kind == "futures":
                future = submit(executor, task, materials.get(task.symbol))
                futures[future] = task
        batch.emit_progress("collecting", tasks[0].kind)
        try:
            self.collect_results(futures, batch.rows)
        finally:
            # Live calls share a profile environment that cannot be restored
            # until native workers finish. Historical sources have their own cutoff.
            executor.shutdown(wait=wait_for_sources, cancel_futures=True)
