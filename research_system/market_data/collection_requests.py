"""Group daily requests, prepare historical derivations and track acquisition progress."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, MutableMapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol, cast

from sqlalchemy.exc import OperationalError

from research_system.common.records import iter_mappings, parse_record
from research_system.market_data.collection_reuse import needs_provider
from research_system.market_data.collection_tasks import (
    CollectionSpec,
    SnapshotIndex,
    date_range,
    symbol_key,
)
from research_system.market_data.contracts import cutoff_at_for_date
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.historical import (
    capability_for_dimension,
    reconstruct_historical_snapshot,
)
from research_system.market_data.kline_price_evidence import enrich_kline_snapshot
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.domain_packs.providers import Cancellation
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.platform.settings import Settings

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator

LOGGER = logging.getLogger("research_system.market_data.collection")
UZI_BASIC_DEPENDENT_SNAPSHOT_TYPES = frozenset(
    {"macro", "industry", "futures", "policy"}
)


class PreferredSources(Protocol):
    def acquire_preferred_archive_source(
        self, *, dimension: str, symbol: str, as_of_date: date, settings: Settings,
    ) -> Mapping[str, Any]: ...

    def rebind_macro_preferred_receipt(
        self, receipt: Mapping[str, Any], *, symbol: str,
    ) -> Mapping[str, Any]: ...

    def complete_macro_source_fallback(
        self,
        receipt: Mapping[str, Any],
        *,
        basic: Mapping[str, Any],
        as_of_date: date,
        exchange_timezone: str,
        settings: Settings,
        deadline_at: float,
        cancellation: Cancellation,
    ) -> Mapping[str, Any]: ...

    def apply_macro_search_fallback(
        self, receipt: Mapping[str, Any], fallback: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


class PrepareDerivation(Protocol):
    def __call__(
        self,
        database: StrategyDatabase,
        *,
        spec: CollectionSpec,
        as_of_date: date,
        registry: DimensionRegistry,
        deadline_at: float,
        cancellation: Cancellation,
    ) -> MutableMapping[str, Any]: ...


class CollectionPhase(StrEnum):
    QUEUED = "queued"
    FETCHING = "fetching"
    PERSISTING = "persisting"
    ARCHIVING = "archiving"
    PROPOSING = "proposing"
    AWAITING_FREEZE = "awaiting_freeze"
    FROZEN = "frozen"
    FAILED = "failed"
    RELEASED = "released"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class CollectionClaim:
    tasks: list[CollectionSpec]
    mode: str
    origin: str | None
    lease_deadline: datetime


@dataclass(slots=True)
class ProviderCheckpoint:
    coordinator: MarketDataCollectionCoordinator
    job_id: str
    worker_id: str
    as_of: date
    symbols: tuple[str, ...]
    total: int
    lock: Lock = field(init=False, default_factory=Lock)
    started_tick: float
    started_at: str = field(init=False, default_factory=lambda: datetime.now(UTC).isoformat())
    persisted_at: float = field(init=False, default=0.0)
    completed: int = field(init=False, default=-1)
    phase: str | None = field(init=False, default=None)
    symbol: str | None = field(init=False, default=None)

    def parse_progress(self, progress: Mapping[str, Any]) -> None:
        completed = max(0, int(progress.get("completed") or 0))
        total = max(1, int(progress.get("total") or self.total))
        phase = str(progress.get("phase") or "collecting")
        snapshot_type = str(progress.get("snapshot_type") or "") or None
        reported = str(progress.get("symbol") or "")
        symbol = reported if reported in self.symbols else (self.symbols[0] if len(self.symbols) == 1 else None)
        tick = monotonic()
        # Emit changes of phase or stock immediately and serialize concurrent callback writes.
        with self.lock:
            if phase == self.phase and symbol == self.symbol and completed < total:
                delta = completed - self.completed
                elapsed = tick - self.persisted_at
                if (delta <= 0 and elapsed < 1.0) or (delta == 1 and elapsed < 0.75):
                    return
            try:
                self.coordinator._record_provider_progress(
                    self.job_id,
                    worker_id=self.worker_id,
                    as_of_date=self.as_of,
                    completed=completed,
                    total=total,
                    phase=phase,
                    snapshot_type=snapshot_type,
                    symbol=symbol,
                    scope_symbols=self.symbols,
                    started_at=self.started_at,
                    elapsed_seconds=max(0.0, tick - self.started_tick),
                )
            except OperationalError as exc:
                LOGGER.warning(
                    "Skipping transient provider progress write due to DB lock on job %s: %s", self.job_id, exc
                )
            else:
                self.completed, self.persisted_at = completed, tick
                self.phase, self.symbol = phase, symbol


@dataclass(slots=True)
class DerivationWave:
    coordinator: MarketDataCollectionCoordinator
    as_of: date
    deadline: float
    cancellation: Cancellation
    index: SnapshotIndex
    results_lock: Lock = field(init=False, default_factory=Lock)
    preferred_lock: Lock = field(init=False, default_factory=Lock)
    preferred: Mapping[str, Any] | None = field(init=False, default=None)
    pending_source: Event | None = field(init=False, default=None)
    search_lock: Lock = field(init=False, default_factory=Lock)
    pending_searches: dict[str, Event] = field(init=False, default_factory=dict)
    searches: dict[str, Mapping[str, Any]] = field(init=False, default_factory=dict)

    def acquire_macro(self, symbol: str, settings: Settings) -> Mapping[str, Any]:
        from research_system.market_data import preferred_archive_sources

        sources: PreferredSources = preferred_archive_sources

        # One preferred receipt per date, rebound to each requesting symbol.
        while True:
            with self.preferred_lock:
                if self.preferred is not None:
                    return sources.rebind_macro_preferred_receipt(self.preferred, symbol=symbol)
                if self.pending_source is None:
                    pending = self.pending_source = Event()
                    break
                pending = self.pending_source
            pending.wait(timeout=30.0)
        try:
            acquired = sources.acquire_preferred_archive_source(
                dimension="3_macro",
                symbol=symbol,
                as_of_date=self.as_of,
                settings=settings,
            )
            with self.preferred_lock:
                self.preferred = deepcopy(acquired)
            return acquired
        finally:
            with self.preferred_lock:
                self.pending_source = None
            pending.set()

    def parse_macro_search(
        self,
        preferred: Mapping[str, Any],
        prepared: Mapping[str, Any],
        exchange_timezone: str,
        settings: Settings,
    ) -> Mapping[str, Any]:
        from research_system.market_data import preferred_archive_sources

        sources: PreferredSources = preferred_archive_sources

        basic = prepared.get("basic") or {}
        industry = str(basic.get("industry") or "综合")
        while True:
            with self.search_lock:
                saved = self.searches.get(industry)
                if saved is not None:
                    break
                pending = self.pending_searches.get(industry)
                if pending is None:
                    owner = self.pending_searches[industry] = Event()
                    break
            pending.wait(timeout=60.0)
        if saved is not None:
            return sources.apply_macro_search_fallback(preferred, saved)
        try:
            completed = sources.complete_macro_source_fallback(
                preferred,
                basic=basic,
                as_of_date=self.as_of,
                exchange_timezone=exchange_timezone,
                settings=settings,
                deadline_at=self.deadline,
                cancellation=self.cancellation,
            )
            if completed.get("native_search") is not None:
                with self.search_lock:
                    self.searches[industry] = deepcopy(completed["native_search"])
            return completed
        finally:
            with self.search_lock:
                del self.pending_searches[industry]
            owner.set()

    def prepare_snapshot(self, spec: CollectionSpec) -> None:
        if self.cancellation.is_set():
            return
        coordinator = self.coordinator
        macro = spec["dimension"] == "3_macro"
        if macro:
            from research_system.market_data.macro_derivation import (
                prepare_macro_derivation as prepare,
            )
        else:
            from research_system.market_data.moat_derivation import (
                prepare_moat_derivation as prepare,
            )

        settings = coordinator.settings or Settings.from_env()
        preferred = None
        # An injected transport must never implicitly acquire from the live provider.
        if coordinator._uses_native_collector:
            from research_system.market_data import preferred_archive_sources

            sources: PreferredSources = preferred_archive_sources

            preferred = (
                self.acquire_macro(spec["symbol"], settings)
                if macro
                else sources.acquire_preferred_archive_source(
                    dimension=spec["dimension"],
                    symbol=spec["symbol"],
                    as_of_date=self.as_of,
                    settings=settings,
                )
            )
        derive = cast(PrepareDerivation, prepare)
        prepared = derive(
            coordinator.database,
            spec=spec,
            as_of_date=self.as_of,
            registry=coordinator.registry,
            deadline_at=self.deadline,
            cancellation=self.cancellation,
        )
        if preferred is not None:
            prepared["preferred_source"] = (
                self.parse_macro_search(preferred, prepared, spec["exchange_timezone"], settings)
                if macro
                else preferred
            )
        kind = coordinator.registry.get(spec["dimension"]).snapshot_type
        with self.results_lock:
            self.index[symbol_key(spec["symbol"]), kind, self.as_of] = {
                "snapshot_type": kind,
                "quality_status": "available",
                "_pit_native_derivation": prepared,
            }

    def prepare_all(self, specs: list[CollectionSpec], concurrency: int) -> None:
        workers = min(len(specs), max(1, concurrency))
        if workers <= 1:
            for spec in specs:
                self.prepare_snapshot(spec)
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="md-derive") as pool:
                futures = [pool.submit(self.prepare_snapshot, spec) for spec in specs]
                for future in as_completed(futures):
                    future.result()


@dataclass(slots=True)
class CollectionWork:
    coordinator: MarketDataCollectionCoordinator
    job_id: str
    worker_id: str
    claim: CollectionClaim
    cancellation: Cancellation
    snapshots: SnapshotIndex = field(init=False, default_factory=dict)
    provider_errors: dict[date, Exception] = field(init=False, default_factory=dict)
    deadline: float | None = field(init=False, default=None)

    def select_daily_requests(self, as_of: date) -> list[CollectionSpec]:
        specs = [spec for spec in self.claim.tasks if spec["start_date"] <= as_of <= spec["end_date"]]
        derivations = [
            spec
            for spec in specs
            if self.claim.origin == "manual"
            and spec["dimension"] in {"3_macro", "14_moat"}
            and as_of != self.coordinator._local_today(spec["exchange_timezone"])
        ]
        active = [
            spec
            for spec in derivations
            if not self.cancellation.is_set()
            and needs_provider(self.coordinator, spec, mode=self.claim.mode, as_of_date=as_of)
        ]
        if active:
            # Historical derivation and all later archive stages share the same deadline.
            if self.deadline is None:
                count = len({spec["symbol"] for spec in self.claim.tasks})
                self.deadline = monotonic() + self.coordinator.archive.budget_seconds(count)
            wave = DerivationWave(self.coordinator, as_of, self.deadline, self.cancellation, self.snapshots)
            wave.prepare_all(active, self.coordinator.store.job_concurrency(self.job_id))
        return [
            spec
            for spec in specs
            if spec not in derivations
            and needs_provider(self.coordinator, spec, mode=self.claim.mode, as_of_date=as_of)
            and (
                as_of == self.coordinator._local_today(spec["exchange_timezone"])
                or capability_for_dimension(spec["dimension"]).can_reconstruct
            )
        ]

    def fetch_sources(self) -> CollectionPhase:
        dates = sorted(
            {day for spec in self.claim.tasks for day in date_range(spec["start_date"], spec["end_date"])}
        )
        for day in dates:
            specs = self.select_daily_requests(day)
            if specs and not self.cancellation.is_set():
                self.fetch_day(day, specs)
        return CollectionPhase.PERSISTING

    def fetch_day(self, as_of: date, specs: list[CollectionSpec]) -> None:
        registry = self.coordinator.registry
        symbols = list(dict.fromkeys(spec["symbol"] for spec in specs))
        dimensions = dict.fromkeys(spec["dimension"] for spec in specs)
        types = [registry.get(dimension).snapshot_type for dimension in dimensions]
        # Dependency expansion must not turn a scoped retry into a full workflow.
        root_route = {contract.snapshot_type for contract in registry}.issubset(types)
        if "market" not in types and UZI_BASIC_DEPENDENT_SNAPSHOT_TYPES.intersection(types):
            types.insert(0, "market")
        checkpoint = ProviderCheckpoint(
            self.coordinator, self.job_id, self.worker_id, as_of, tuple(symbols), len(specs), monotonic()
        )
        checkpoint.parse_progress(
            {"phase": "starting", "snapshot_type": types[0], "completed": 0, "total": len(specs)}
        )
        try:
            snapshots = self.query_provider(specs, symbols, types, root_route, checkpoint)
        except Exception as exc:  # noqa: BLE001 - provider failure becomes task state
            record_runtime_failure("market.provider_day", exc)
            self.provider_errors[as_of] = exc
        else:
            checkpoint.parse_progress(
                {"phase": "persisting", "snapshot_type": None, "completed": len(specs), "total": len(specs)}
            )
            self.parse_snapshots(as_of, specs, snapshots)

    def query_provider(
        self,
        specs: list[CollectionSpec],
        symbols: list[str],
        types: list[str],
        root_route: bool,
        checkpoint: ProviderCheckpoint,
    ) -> Iterable[Mapping[str, Any]]:
        as_of = checkpoint.as_of
        today = self.coordinator._local_today
        return self.coordinator.collector(
            query=(
                "显式 Point-in-Time 行情数据采集"
                if all(as_of == today(spec["exchange_timezone"]) for spec in specs)
                else f"历史 Point-in-Time 自动重建，截至 {as_of.isoformat()}"
            ),
            symbols=symbols,
            snapshot_types=types,
            cache_root=None,
            research_profile="deep",
            max_workers=self.coordinator.store.job_concurrency(self.job_id),
            uzi_root_route=root_route,
            uzi_root_route_mode="skill",
            no_resume=root_route,
            cancellation=self.cancellation,
            progress_callback=checkpoint.parse_progress,
            as_of_date=as_of if any(as_of != today(spec["exchange_timezone"]) for spec in specs) else None,
            cutoff_at=(
                cutoff_at_for_date(as_of, specs[0]["exchange_timezone"])
                if any(as_of != today(spec["exchange_timezone"]) for spec in specs)
                else None
            ),
        )

    def parse_snapshots(self, as_of: date, specs: list[CollectionSpec], snapshots: Iterable[object]) -> None:
        dimensions = {
            self.coordinator.registry.get(spec["dimension"]).snapshot_type: spec["dimension"] for spec in specs
        }
        historical = any(as_of != self.coordinator._local_today(spec["exchange_timezone"]) for spec in specs)
        for snapshot in iter_mappings(snapshots):
            kind = str(snapshot.get("snapshot_type") or "")
            dimension = dimensions.get(kind)
            prepared = dict(snapshot)
            if historical:
                if dimension is None:
                    continue
                reconstruction = parse_record(prepared.get("historical_reconstruction"))
                if (
                    reconstruction.get("safe") is not True
                    or reconstruction.get("requested_as_of_date") != as_of.isoformat()
                ):
                    rebuilt = reconstruct_historical_snapshot(prepared, dimension=dimension, as_of_date=as_of)
                    if rebuilt is None:
                        continue
                    prepared = rebuilt
            collector = self.coordinator.price_evidence_collector
            if dimension == "2_kline" and collector is not None and not self.cancellation.is_set():
                prepared = enrich_kline_snapshot(prepared, as_of_date=as_of, collector=collector)
            self.snapshots[symbol_key(str(prepared.get("symbol") or "")), kind, as_of] = prepared

    def persist_tasks(self) -> CollectionPhase:
        for spec in self.claim.tasks:
            if self.cancellation.is_set():
                self.coordinator.settlement.cancel_task(spec["id"], job_id=self.job_id, worker_id=self.worker_id)
                continue
            try:
                self.coordinator._process_task(
                    spec,
                    by_key=self.snapshots,
                    provider_errors=self.provider_errors,
                    worker_id=self.worker_id,
                )
            except Exception as exc:  # noqa: BLE001 - isolate one task from the batch
                record_runtime_failure("market.run_task", exc)
                self.coordinator.settlement.fail_task(
                    spec["id"], exc, stage="task", job_id=self.job_id, worker_id=self.worker_id
                )
        if not self.coordinator.settlement.checkpoint_sources(self.job_id, worker_id=self.worker_id):
            return CollectionPhase.RELEASED
        return CollectionPhase.ARCHIVING

    def archive_research(self) -> CollectionPhase:
        if not self.cancellation.is_set():
            self.coordinator.archive.run_stages(
                self.job_id,
                worker_id=self.worker_id,
                cancellation=self.cancellation,
                deadline_at=self.deadline,
                task_ids=tuple(spec["id"] for spec in self.claim.tasks),
            )
        return CollectionPhase.PROPOSING

    def run_under_lease(self) -> CollectionPhase:
        steps = {
            CollectionPhase.FETCHING: self.fetch_sources,
            CollectionPhase.PERSISTING: self.persist_tasks,
            CollectionPhase.ARCHIVING: self.archive_research,
        }
        phase = CollectionPhase.FETCHING
        while phase in steps:
            phase = steps[phase]()
        return phase
