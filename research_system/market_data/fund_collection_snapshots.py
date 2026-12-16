"""Resolve a fund holdings snapshot or collect one within a leased observation window."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from threading import Event
from typing import Any, Protocol, TypedDict
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from research_system.common.failures import record_runtime_failure
from research_system.common.records import parse_record, parse_values
from research_system.market_data.bundles import BundlePublisher, IncompleteBundleError
from research_system.market_data.contracts import SnapshotIngestInput, SnapshotStatus
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_jobs import (
    FUND_EXCHANGE_TIMEZONE,
    FUND_MARKET,
    FundClaim,
    FundExpansionFailure,
    fund_dimension,
    lock_fund_job,
)
from research_system.market_data.fund_collection_leases import (
    CancellationView,
    FundCollectionLeases,
    FundExpansionCancelled,
    FundExpansionLeaseLost,
    owns_active_parent_lease,
)
from research_system.market_data.fund_collection_results import FundCollectionResults
from research_system.market_data.fund_holdings_contracts import (
    FundTopHoldingsPayload,
    validate_fund_top_holdings_payload,
    validate_persisted_fund_top_holdings,
)
from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataCollectionTask,
    MarketDataSnapshot,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import SnapshotResolver
from research_system.persistence.database import StrategyDatabase


class SnapshotReference(TypedDict):
    checkpoint: Mapping[str, Any]
    fund_code: str
    as_of_date: date


class HoldingsSource(Protocol):
    def __call__(
        self, claimed: FundClaim, *, cancellation: Event | CancellationView
    ) -> Mapping[str, Any]: ...


class HoldingsAdapter(Protocol):
    def adapt(
        self,
        raw: Mapping[str, Any],
        /,
        *,
        fund_code: str,
        as_of_date: date,
        exchange_timezone: str,
        top_n: int,
        observed_at: datetime,
        collection_task_id: str,
        provider_attempt_id: str,
    ) -> SnapshotIngestInput: ...


@dataclass(frozen=True)
class FundSnapshot:
    snapshot: MarketDataSnapshot
    audited_payload: FundTopHoldingsPayload | None

    def parse_holdings(self) -> list[Mapping[str, Any]]:
        payload = self.audited_payload
        if payload is None:
            payload = validate_fund_top_holdings_payload(parse_record(self.snapshot.payload_json))
        return [item.model_dump(mode="json", exclude_none=False) for item in payload.holdings]


def audit_saved_snapshot(
    repository: MarketDataRepository, snapshot: MarketDataSnapshot
) -> FundSnapshot | None:
    try:
        payload = validate_persisted_fund_top_holdings(
            snapshot,
            evidence=repository.list_snapshot_evidence(snapshot.id),
        )
    except (TypeError, ValueError) as exc:
        # An invalid lineage or missing document forbids reuse of this snapshot.
        record_runtime_failure("fund.reuse_audit", exc)
        return None
    return FundSnapshot(snapshot, payload)


def parse_contract_failure(
    snapshot: MarketDataSnapshot,
    claimed: FundClaim,
    local_today: Callable[[], date],
) -> FundExpansionFailure:
    validation = parse_record(snapshot.validation_json)
    errors = list(validation.get("semantic_errors") or validation.get("errors") or [])
    provider_errors = parse_values(validation.get("provider_errors"))
    reconstruction = parse_record(validation.get("historical_reconstruction"))
    historical_retryable = bool(reconstruction.get("retryable"))
    return FundExpansionFailure(
        "fund_top_holdings_contract_gap",
        "; ".join(str(item) for item in [*errors, *provider_errors])[:4000]
        or "基金快照未形成精确十只 A 股持仓",
        provider_status=("historical_provider_error" if historical_retryable else snapshot.status),
        retryable=(claimed["as_of_date"] == local_today() or historical_retryable),
        snapshot_id=snapshot.id,
    )


@dataclass
class FundCollectionSnapshots:
    database: StrategyDatabase
    registry: DimensionRegistry
    leases: FundCollectionLeases
    results: FundCollectionResults
    collection_time: Callable[[], datetime]
    local_today: Callable[[], date]
    load_current: HoldingsSource
    load_historical: HoldingsSource

    def prepare_holdings(
        self,
        claimed: FundClaim,
        worker_cancellation: CancellationView,
        adapter: HoldingsAdapter,
    ) -> tuple[MarketDataSnapshot, MarketDataBundle | None, list[Mapping[str, Any]]]:
        if worker_cancellation.is_set():
            raise FundExpansionCancelled()
        resolved = self.resolve_or_collect(claimed, worker_cancellation, adapter)
        snapshot = resolved.snapshot
        if not self.results.checkpoint_parent_snapshot(
            claimed["job_id"],
            claimed["task_id"],
            snapshot,
            lease_owner=claimed["lease_owner"],
        ):
            raise FundExpansionLeaseLost()
        if snapshot.status != SnapshotStatus.AVAILABLE.value:
            raise parse_contract_failure(snapshot, claimed, self.local_today)
        bundle = (
            self.ensure_parent_bundle(claimed, snapshot) if claimed["publish_when_complete"] else None
        )
        holdings = resolved.parse_holdings()
        if not self.results.checkpoint_parent_bundle_and_holdings(
            claimed["job_id"],
            claimed["task_id"],
            bundle=bundle,
            holdings=holdings,
            lease_owner=claimed["lease_owner"],
        ):
            raise FundExpansionLeaseLost()
        return snapshot, bundle, holdings

    def resolve_or_collect(
        self,
        claimed: FundClaim,
        cancellation: Event | CancellationView,
        adapter: HoldingsAdapter,
    ) -> FundSnapshot:
        saved = self.checkpoint_snapshot(claimed)
        if saved is not None:
            return saved
        current_date = self.local_today()
        # A forced refresh can resume its own audited checkpoint, never another job's snapshot.
        if claimed["mode"] == "missing_or_stale":
            existing = self.existing_snapshot(claimed, current_date)
            if existing is not None:
                return existing
        if cancellation.is_set():
            raise FundExpansionCancelled()
        try:
            persisted = self.collect_parent(
                claimed, cancellation, adapter, historical=claimed["as_of_date"] != current_date
            )
        except (FundExpansionFailure, FundExpansionCancelled, FundExpansionLeaseLost):
            raise
        except (
            SQLAlchemyError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            ImportError,
        ) as exc:
            raise FundExpansionFailure(
                "fund_snapshot_collection_failed",
                f"{exc.__class__.__name__}: 当前基金持仓采集失败",
                provider_status="provider_error",
                retryable=True,
            ) from exc
        return FundSnapshot(persisted, None)

    def existing_snapshot(self, claimed: FundClaim, current_date: date) -> FundSnapshot | None:
        with self.database.session() as session:
            now = self.collection_time()
            repository = MarketDataRepository(session)
            snapshot = SnapshotResolver(repository, registry=self.registry).resolve_snapshot(
                symbol=claimed["fund_code"],
                market=FUND_MARKET,
                dimension=fund_dimension(self.registry),
                as_of_date=claimed["as_of_date"],
                cutoff_at=now if claimed["as_of_date"] == current_date else None,
                exchange_timezone=FUND_EXCHANGE_TIMEZONE,
                now=now,
            )
            if snapshot is None:
                return None
            return audit_saved_snapshot(repository, snapshot)

    def collect_parent(
        self,
        claimed: FundClaim,
        cancellation: Event | CancellationView,
        adapter: HoldingsAdapter,
        *,
        historical: bool,
    ) -> MarketDataSnapshot:
        collection_started_at = self.collection_time()
        load = self.load_historical if historical else self.load_current
        raw = load(claimed, cancellation=cancellation)
        self.leases.raise_if_cancelled(
            claimed["job_id"],
            cancellation,
            lease_owner=claimed["lease_owner"],
        )
        observed_at = self.collection_time()
        if observed_at < collection_started_at:
            raise FundExpansionFailure(
                "fund_collection_clock_invalid",
                "基金采集完成时间早于开始时间，无法形成可信观测窗口",
                provider_status="clock_invalid",
                retryable=False,
            )
        observed_as_of_date = observed_at.astimezone(ZoneInfo(FUND_EXCHANGE_TIMEZONE)).date()
        ingest = adapter.adapt(
            raw,
            fund_code=claimed["fund_code"],
            # A live response belongs to the Shanghai date on which the
            # provider call completed.  Never backdate data observed after
            # midnight into the previous day's PIT snapshot.
            as_of_date=(claimed["as_of_date"] if historical else observed_as_of_date),
            exchange_timezone=FUND_EXCHANGE_TIMEZONE,
            top_n=10,
            observed_at=observed_at,
            collection_task_id=claimed["task_id"],
            provider_attempt_id=f"{claimed['task_id']}:{claimed['attempt']}",
        )
        persisted = self.persist_parent(claimed, ingest)
        if not historical and observed_as_of_date != claimed["as_of_date"]:
            raise FundExpansionFailure(
                "fund_collection_crossed_market_day",
                "基金实时采集跨越上海午夜；结果已按次日落库，禁止回填到前一日",
                provider_status="market_day_advanced",
                retryable=False,
                snapshot_id=persisted.id,
            )
        return persisted

    def persist_parent(self, claimed: FundClaim, ingest: SnapshotIngestInput) -> MarketDataSnapshot:
        with self.database.session() as session:
            job = lock_fund_job(session, claimed["job_id"])
            task = session.get(MarketDataCollectionTask, claimed["task_id"])
            if (
                job is None
                or task is None
                or not owns_active_parent_lease(
                    job,
                    task,
                    lease_owner=claimed["lease_owner"],
                    now=self.collection_time(),
                )
            ):
                if job is not None and job.cancel_requested:
                    raise FundExpansionCancelled()
                raise FundExpansionLeaseLost()
            return SnapshotIngestionService(
                MarketDataRepository(session), registry=self.registry
            ).ingest(ingest)

    def checkpoint_snapshot(self, claimed: SnapshotReference) -> FundSnapshot | None:
        snapshot_id = str(claimed["checkpoint"].get("parent_snapshot_id") or "").strip()
        if not snapshot_id:
            return None
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            snapshot = repository.get_snapshot(snapshot_id)
            if snapshot is None:
                return None
            if (
                snapshot.symbol != claimed["fund_code"]
                or snapshot.market != FUND_MARKET
                or snapshot.dimension != fund_dimension(self.registry)
                or snapshot.as_of_date != claimed["as_of_date"]
                or snapshot.contract_version != self.registry.contract_version
                or snapshot.status != SnapshotStatus.AVAILABLE.value
                or snapshot.revoked_at is not None
            ):
                return None
            return audit_saved_snapshot(repository, snapshot)

    def ensure_parent_bundle(self, claimed: FundClaim, snapshot: MarketDataSnapshot) -> MarketDataBundle:
        bundle_id = str(claimed["checkpoint"].get("parent_bundle_id") or "").strip()
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            candidates = []
            if bundle_id:
                candidates.append(repository.get_bundle(bundle_id))
            candidates.extend(
                repository.list_bundles(
                    symbol=claimed["fund_code"],
                    market=FUND_MARKET,
                    as_of_date=claimed["as_of_date"],
                    include_invalidated=False,
                    limit=20,
                )
            )
            seen: set[str] = set()
            for bundle in candidates:
                if bundle is None or bundle.id in seen:
                    continue
                seen.add(bundle.id)
                items = repository.list_bundle_items(bundle.id)
                if (
                    bundle.invalidated_at is None
                    and bundle.symbol == claimed["fund_code"]
                    and bundle.market == FUND_MARKET
                    and bundle.as_of_date == claimed["as_of_date"]
                    and bundle.contract_version == self.registry.contract_version
                    and len(items) == 1
                    and items[0].snapshot_id == snapshot.id
                ):
                    return bundle
        now = self.collection_time()
        try:
            with self.database.session() as session:
                return BundlePublisher(MarketDataRepository(session), registry=self.registry).publish(
                    symbol=claimed["fund_code"],
                    market=FUND_MARKET,
                    as_of_date=claimed["as_of_date"],
                    cutoff_at=now if claimed["as_of_date"] == self.local_today() else None,
                    exchange_timezone=FUND_EXCHANGE_TIMEZONE,
                    published_by="fund_holding_collection",
                    now=now,
                )
        except IncompleteBundleError as exc:
            raise FundExpansionFailure(
                "fund_top_holdings_bundle_incomplete",
                "基金前十大持仓未满足单槽 PIT Bundle 合同："
                + ", ".join(exc.missing_dimensions + exc.blocked_dimensions),
                provider_status="bundle_incomplete",
                retryable=claimed["as_of_date"] == self.local_today(),
                snapshot_id=snapshot.id,
            ) from exc
