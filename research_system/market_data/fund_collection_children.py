"""Resume linked stock jobs or dispatch one sorted wave of missing dimensions per fund attempt."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session

from research_system.market_data.collection_jobs import (
    EQUITY_COLLECTION_JOB_TYPES,
    market_scope,
)
from research_system.market_data.collection_settlement import job_tasks
from research_system.market_data.contracts import CollectionStatus, canonical_hash
from research_system.market_data.fund_collection_jobs import (
    FundChildRun,
    FundClaim,
    FundExpansionFailure,
    lock_fund_job,
    parse_fund_checkpoint,
)
from research_system.market_data.fund_collection_leases import (
    CancellationView,
    FundCollectionLeases,
    FundExpansionLeaseLost,
    lease_expired,
    owns_active_parent_lease,
)
from research_system.market_data.fund_collection_results import FundCollectionResults
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_collection import (
    research_archive_gap_dimensions,
)
from research_system.persistence.database import StrategyDatabase

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


_TERMINAL = {
    CollectionStatus.SUCCEEDED.value,
    CollectionStatus.PARTIAL.value,
    CollectionStatus.FAILED.value,
    CollectionStatus.CANCELLED.value,
}


def parse_child_scope(child: MarketDataCollectionJob) -> tuple[list[str], list[str]]:
    return list(child.symbols_json or []), list(child.dimensions_json or [])


def parse_checkpoint_ids(checkpoint: Mapping[str, Any]) -> set[str]:
    return {str(job_id) for job_id in checkpoint.get("child_job_ids", []) if str(job_id).strip()}


def linked_children(session: Session, parent_job_id: str) -> list[MarketDataCollectionJob]:
    return list(
        session.scalars(
            select(MarketDataCollectionJob)
            .where(
                MarketDataCollectionJob.parent_job_id == parent_job_id,
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                MarketDataCollectionJob.status.in_(
                    (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)
                ),
                MarketDataCollectionJob.cancel_requested.is_(False),
            )
            .order_by(MarketDataCollectionJob.created_at, MarketDataCollectionJob.id)
        )
    )


def running_tasks(session: Session, child_id: str) -> list[MarketDataCollectionTask]:
    return [
        task for task in job_tasks(session, child_id) if task.status == CollectionStatus.RUNNING.value
    ]


def can_reclaim(
    child: MarketDataCollectionJob, tasks: list[MarketDataCollectionTask], now: datetime
) -> bool:
    return (
        child.status == CollectionStatus.RUNNING.value
        and lease_expired(child.lease_until, now=now)
        and all(lease_expired(task.lease_until, now=now) for task in tasks)
    )


def requeue_child(
    child: MarketDataCollectionJob, tasks: list[MarketDataCollectionTask], now: datetime
) -> None:
    rows: tuple[MarketDataCollectionJob | MarketDataCollectionTask, ...] = (child, *tasks)
    for row in rows:
        row.status = CollectionStatus.QUEUED.value
        row.lease_owner = None
        row.lease_until = None
        row.completed_at = None
        row.updated_at = now


def child_action(
    session: Session,
    child_job_id: str,
    collection_time: Callable[[], datetime],
) -> Literal["finished", "run", "wait"]:
    # The no-op update serializes reclaim on SQLite as well as PostgreSQL.
    locked = session.execute(
        update(MarketDataCollectionJob)
        .where(MarketDataCollectionJob.id == child_job_id)
        .values(updated_at=MarketDataCollectionJob.updated_at)
    )
    child = session.get(MarketDataCollectionJob, child_job_id)
    if cast(CursorResult[tuple[()]], locked).rowcount != 1 or child is None:
        raise FundExpansionFailure(
            "fund_child_collection_missing",
            "基金持仓子采集任务已丢失",
            provider_status="child_job_missing",
            retryable=True,
        )
    if child.status in _TERMINAL:
        return "finished"
    if child.status == CollectionStatus.QUEUED.value:
        return "run"
    now = collection_time()
    tasks = running_tasks(session, child_job_id)
    if can_reclaim(child, tasks, now):
        requeue_child(child, tasks, now)
        return "run"
    return "wait"


@dataclass
class FundCollectionChildren:
    database: StrategyDatabase
    equity_collection: MarketDataCollectionCoordinator
    collection_time: Callable[[], datetime]
    leases: FundCollectionLeases
    results: FundCollectionResults
    missing_dimensions: Callable[[str, date, list[str]], list[str]]

    def run_children(
        self,
        claimed: FundClaim,
        *,
        holdings: list[Mapping[str, Any]],
        cancellation: Event | CancellationView,
    ) -> list[FundChildRun]:
        pending = self.select_pending(claimed)
        if pending:
            # A resumed attempt must not issue a second wave against remaining provider gaps.
            for run in pending:
                self.leases.raise_if_cancelled(
                    claimed["job_id"], cancellation, lease_owner=claimed["lease_owner"]
                )
                self.execute_child(claimed, run, cancellation)
            return pending
        # Injected equity coordinators may omit research archiving.
        archive_requested = bool(
            claimed["origin"] == "manual"
            and getattr(self.equity_collection, "research_archive_enabled", False)
        )
        groups = self.group_holdings(claimed, holdings, archive_requested)
        launched: list[FundChildRun] = []
        for dimensions, symbols in sorted(groups.items(), key=lambda item: item[1]):
            self.leases.raise_if_cancelled(
                claimed["job_id"], cancellation, lease_owner=claimed["lease_owner"]
            )
            run = self.create_child(claimed, symbols, dimensions, archive_requested)
            self.execute_child(claimed, run, cancellation)
            launched.append(run)
        return launched

    def group_holdings(
        self,
        claimed: FundClaim,
        holdings: list[Mapping[str, Any]],
        archive_requested: bool,
    ) -> dict[tuple[str, ...], list[str]]:
        groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
        retry_scope = claimed["retry_scope_by_symbol"]
        for holding in holdings:
            symbol = str(holding["symbol"])
            if retry_scope and symbol not in retry_scope:
                continue
            requested_dimensions = claimed["equity_dimensions"]
            if retry_scope:
                selected = set(retry_scope[symbol])
                requested_dimensions = [
                    dimension for dimension in requested_dimensions if dimension in selected
                ]
            missing = tuple(
                requested_dimensions
                if retry_scope or claimed["mode"] == "force_all"
                else self.missing_dimensions(
                    symbol,
                    claimed["as_of_date"],
                    requested_dimensions,
                )
            )
            if archive_requested and not retry_scope:
                # A full explicit fund job includes research documents even
                # when all structured rows already exist. The child reuses
                # those rows and only acquires their still-missing evidence.
                with self.database.session() as session:
                    research_missing = research_archive_gap_dimensions(
                        MarketDataRepository(session),
                        registry=self.equity_collection.registry,
                        symbol=symbol,
                        market=market_scope(symbol)[0],
                        as_of_date=claimed["as_of_date"],
                        dimensions=requested_dimensions,
                    )
                missing_set = {*missing, *research_missing}
                missing = tuple(
                    dimension for dimension in requested_dimensions if dimension in missing_set
                )
            if missing:
                groups[missing].append(symbol)

        return groups

    def create_child(
        self,
        claimed: FundClaim,
        symbols: list[str],
        dimensions: tuple[str, ...],
        archive_requested: bool,
    ) -> FundChildRun:
        idempotency_key = self.child_idempotency_key(
            claimed["job_id"],
            symbols=symbols,
            dimensions=dimensions,
        )
        child = self.equity_collection.create_job(
            tenant_id=claimed["tenant_id"],
            user_id=claimed["user_id"],
            actor_id=claimed["actor_id"],
            symbols=symbols,
            start_date=claimed["as_of_date"],
            end_date=claimed["as_of_date"],
            dimensions=list(dimensions),
            mode="force_all" if claimed["retry_scope_by_symbol"] else claimed["mode"],
            max_concurrency=claimed["max_concurrency"],
            publish_when_complete=claimed["publish_when_complete"],
            idempotency_key=idempotency_key,
            origin=claimed["origin"],
            subscription_id=claimed["subscription_id"],
            parent_job_id=claimed["job_id"],
            submit=False,
            include_research_archive=archive_requested,
        )
        return {
            "job_id": child["id"],
            "symbols": list(symbols),
            "dimensions": list(dimensions),
            "status": child["status"],
            "attempt": claimed["attempt"],
        }

    def execute_child(
        self,
        claimed: FundClaim,
        run: FundChildRun,
        cancellation: Event | CancellationView,
    ) -> None:
        if not self.results.append_child_checkpoint(
            claimed["job_id"],
            claimed["task_id"],
            run,
            lease_owner=claimed["lease_owner"],
        ):
            raise FundExpansionLeaseLost()
        if "wait_for_existing" in run and run.pop("wait_for_existing"):
            completed = self.wait_for_child(claimed, run["job_id"], cancellation=cancellation)
        else:
            self.equity_collection.run_job_now(run["job_id"])
            self.leases.raise_if_cancelled(
                claimed["job_id"], cancellation, lease_owner=claimed["lease_owner"]
            )
            completed = self.equity_collection.get_job(
                run["job_id"],
                tenant_id=claimed["tenant_id"],
                user_id=claimed["user_id"],
            )
        run["status"] = completed["status"]
        if not self.results.replace_child_checkpoint(
            claimed["job_id"],
            claimed["task_id"],
            run,
            lease_owner=claimed["lease_owner"],
        ):
            raise FundExpansionLeaseLost()

    def child_idempotency_key(
        self,
        parent_job_id: str,
        *,
        symbols: list[str],
        dimensions: tuple[str, ...],
    ) -> str:
        """Return a restart-stable key and advance only after terminal work.

        The persisted generation solves two distinct cases: an active child is
        always reclaimed after a crash, while a later explicit retry of the
        exact same unresolved scope still receives a fresh executable job.
        """

        scope_hash = canonical_hash(
            {
                "parent_job_id": parent_job_id,
                "symbols": symbols,
                "dimensions": dimensions,
            }
        )[:20]
        base_key = f"fund-child:{parent_job_id}:{scope_hash}"
        with self.database.session() as session:
            children = list(
                session.scalars(
                    select(MarketDataCollectionJob).where(
                        MarketDataCollectionJob.parent_job_id == parent_job_id,
                        MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                    )
                )
            )
            scope = (symbols, list(dimensions))
            same_scope_count = sum(parse_child_scope(child) == scope for child in children)
        return base_key if same_scope_count == 0 else f"{base_key}:{same_scope_count}"

    def select_pending(self, claimed: FundClaim) -> list[FundChildRun]:
        # The child can commit immediately before a crash, before its parent checkpoint is updated.
        with self.database.session() as session:
            parent = lock_fund_job(session, claimed["job_id"])
            task = session.get(MarketDataCollectionTask, claimed["task_id"])
            now = self.collection_time()
            if (
                parent is None
                or task is None
                or not owns_active_parent_lease(
                    parent,
                    task,
                    lease_owner=claimed["lease_owner"],
                    now=now,
                )
            ):
                raise FundExpansionLeaseLost()
            checkpoint = parse_fund_checkpoint(parent)
            checkpoint_ids = parse_checkpoint_ids(checkpoint)
            pending: list[FundChildRun] = []
            for child in linked_children(session, claimed["job_id"]):
                if child.tenant_id != claimed["tenant_id"] or child.user_id != claimed["user_id"]:
                    continue
                checkpoint_ids.add(child.id)
                tasks = running_tasks(session, child.id)
                live = child.status == CollectionStatus.RUNNING.value and not can_reclaim(
                    child, tasks, now
                )
                if not live:
                    requeue_child(child, tasks, now)
                symbols, dimensions = parse_child_scope(child)
                pending.append(
                    {
                        "job_id": child.id,
                        "symbols": symbols,
                        "dimensions": dimensions,
                        "status": child.status,
                        "attempt": claimed["attempt"],
                        "wait_for_existing": live,
                    }
                )
            if checkpoint_ids:
                checkpoint["child_job_ids"] = sorted(checkpoint_ids)
                parent.checkpoint_json = checkpoint
                parent.updated_at = now
        return pending

    def wait_for_child(
        self,
        claimed: FundClaim,
        child_job_id: str,
        *,
        cancellation: Event | CancellationView,
        timeout_seconds: float = 7_200,
    ) -> Mapping[str, Any]:
        deadline = monotonic() + max(float(timeout_seconds), 1.0)
        while True:
            self.leases.raise_if_cancelled(
                claimed["job_id"], cancellation, lease_owner=claimed["lease_owner"]
            )
            with self.database.session() as session:
                action = child_action(session, child_job_id, self.collection_time)
            if action != "wait":
                if action == "run":
                    self.equity_collection.run_job_now(child_job_id)
                return self.equity_collection.get_job(
                    child_job_id,
                    tenant_id=claimed["tenant_id"],
                    user_id=claimed["user_id"],
                )
            if monotonic() >= deadline:
                raise TimeoutError("fund child durable wait timed out")
            Event().wait(0.25)
