"""Keep the fund parent and its single holdings task on the same lease."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event, RLock
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy.exc import SQLAlchemyError

from research_system.common.failures import record_runtime_failure
from research_system.common.timeutil import as_aware_utc, timestamp_iso
from research_system.contracts.collection_jobs import CollectionJobRequest
from research_system.market_data.collection_publication import parse_freeze_time
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_jobs import (
    FundClaim,
    lock_fund_job,
    parent_task,
    parse_agent_recovery,
    parse_fund_checkpoint,
    parse_fund_retry_scope,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.core.id_utils import generate_ulid

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator

LEASE_DURATION = timedelta(minutes=3)
RENEW_INTERVAL_SECONDS = 10.0
DURABLE_SIGNAL_POLL_SECONDS = 0.25


class FundExpansionCancelled(RuntimeError):
    pass


class FundExpansionLeaseLost(RuntimeError):
    """Stop a reclaimed ordinary fund worker without stale writes."""


class CancellationView:
    def __init__(self, *events: Event) -> None:
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        deadline = None if timeout is None else monotonic() + max(timeout, 0.0)
        while not self.is_set():
            remaining = None if deadline is None else max(deadline - monotonic(), 0.0)
            if remaining == 0.0:
                return False
            self._events[0].wait(0.05 if remaining is None else min(0.05, remaining))
        return True


def parse_recovery_deadline(value: object) -> datetime | None:
    if isinstance(value, str) and value.strip():
        # Legacy recovery records treat an invalid date as an absent lease.
        normalized = value.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(normalized)
        except ValueError as exc:
            record_runtime_failure("fund.recovery_deadline", exc)
    return value if isinstance(value, datetime) else None


def lease_expired(value: datetime | None, *, now: datetime) -> bool:
    return value is None or as_aware_utc(value) <= now.astimezone(UTC)


def owns_active_parent_lease(
    job: MarketDataCollectionJob,
    task: MarketDataCollectionTask,
    *,
    lease_owner: str,
    now: datetime,
    allow_cancel_requested: bool = False,
) -> bool:
    return bool(
        job.status == CollectionStatus.RUNNING.value
        and task.status == CollectionStatus.RUNNING.value
        and job.lease_owner == lease_owner
        and task.lease_owner == lease_owner
        and not lease_expired(job.lease_until, now=now)
        and not lease_expired(task.lease_until, now=now)
        and (allow_cancel_requested or not job.cancel_requested)
    )


def active_parent_pair(
    job: MarketDataCollectionJob | None, task: MarketDataCollectionTask | None,
    lease_owner: str, now: datetime,
) -> tuple[MarketDataCollectionJob, MarketDataCollectionTask] | None:
    if job is None or task is None:
        return None
    if not owns_active_parent_lease(job, task, lease_owner=lease_owner, now=now, allow_cancel_requested=True):
        return None
    return job, task


@dataclass
class FundCollectionLeases:
    database: StrategyDatabase
    collection_time: Callable[[], datetime]

    def claim_parent(
        self,
        job_id: str,
        lock: RLock,
        equity_collection: MarketDataCollectionCoordinator,
    ) -> FundClaim | None:
        with lock, self.database.session() as session:
            job = lock_fund_job(session, job_id)
            if (
                job is None
                or job.cancel_requested
                or job.status != CollectionStatus.QUEUED.value
            ):
                return None
            task = parent_task(session, job.id)
            if task.status != CollectionStatus.QUEUED.value:
                return None
            now = self.collection_time()
            worker_id = f"fund-holding:{generate_ulid()}"
            lease_until = now + LEASE_DURATION
            job.started_at = job.started_at or now
            task.attempt_count += 1
            rows: tuple[MarketDataCollectionJob, MarketDataCollectionTask] = (job, task)
            for row in rows:
                row.status = CollectionStatus.RUNNING.value
                row.lease_owner = worker_id
                row.lease_until = lease_until
                row.updated_at = now
            request = CollectionJobRequest.from_db(job.request_json)
            checkpoint = parse_fund_checkpoint(job)
            return {
                "job_id": job.id,
                "task_id": task.id,
                "lease_owner": worker_id,
                "lease_until": lease_until,
                "tenant_id": job.tenant_id,
                "user_id": job.user_id,
                "actor_id": job.requested_by,
                "origin": job.origin,
                "subscription_id": job.subscription_id,
                "fund_code": request.fund_code or task.symbol,
                "as_of_date": task.start_date,
                "mode": job.mode,
                "max_concurrency": job.max_concurrency,
                "publish_when_complete": job.publish_when_complete,
                "investment_cycle": request.investment_cycle or "long_term",
                "equity_dimensions": list(
                    request.equity_dimensions
                    or equity_collection.registry.dimension_ids
                ),
                "retry_scope_by_symbol": parse_fund_retry_scope(checkpoint),
                "attempt": task.attempt_count,
                "checkpoint": checkpoint,
            }

    def raise_if_cancelled(
        self, parent_job_id: str, cancellation: Event | CancellationView, *, lease_owner: str,
    ) -> None:
        signalled = cancellation.is_set()
        if signalled and not isinstance(cancellation, CancellationView):
            raise FundExpansionCancelled()
        # The combined signal can also mean lease loss. Only a live owner may write cancellation.
        with self.database.session() as session:
            parent = session.get(MarketDataCollectionJob, parent_job_id)
            if parent is None:
                raise FundExpansionLeaseLost()
            task = parent_task(session, parent_job_id)
            if not owns_active_parent_lease(
                parent, task, lease_owner=lease_owner, now=self.collection_time(), allow_cancel_requested=True,
            ):
                raise FundExpansionLeaseLost()
            cancelled = bool(parent.cancel_requested)
        if signalled or cancelled:
            raise FundExpansionCancelled()

    def renew_lease(
        self,
        job_id: str,
        task_id: str,
        lease_owner: str,
    ) -> Literal["lost", "cancelled", "renewed"]:
        now = self.collection_time()
        with self.database.session() as session:
            job = lock_fund_job(session, job_id)
            task = session.get(MarketDataCollectionTask, task_id)
            pair = active_parent_pair(job, task, lease_owner, now)
            if pair is None:
                return "lost"
            job, task = pair
            if job.cancel_requested:
                return "cancelled"
            lease_until = now + LEASE_DURATION
            job.lease_until = lease_until
            job.updated_at = now
            task.lease_until = lease_until
            task.updated_at = now
            return "renewed"

    def inspect_lease(
        self,
        job_id: str,
        task_id: str,
        lease_owner: str,
    ) -> Literal["lost", "cancelled", "active"]:
        now = self.collection_time()
        with self.database.session() as session:
            job = session.get(MarketDataCollectionJob, job_id)
            task = session.get(MarketDataCollectionTask, task_id)
            pair = active_parent_pair(job, task, lease_owner, now)
            if pair is None:
                return "lost"
            return "cancelled" if pair[0].cancel_requested else "active"

    def heartbeat(
        self,
        job_id: str,
        task_id: str,
        lease_owner: str,
        initial_lease_until: datetime,
        stop: Event,
        lost: Event,
        durable_cancel: Event,
    ) -> None:
        lease_deadline = parse_freeze_time(initial_lease_until, fallback=self.collection_time())
        renew_at = monotonic() + RENEW_INTERVAL_SECONDS
        while True:
            remaining = (lease_deadline - self.collection_time()).total_seconds()
            if remaining <= 0:
                lost.set()
                return
            until_renew = max(renew_at - monotonic(), 0.0)
            if stop.wait(
                min(DURABLE_SIGNAL_POLL_SECONDS, remaining, until_renew)
            ):
                return
            try:
                state = self.inspect_lease(
                    job_id,
                    task_id,
                    lease_owner,
                )
                if state == "cancelled":
                    durable_cancel.set()
                    return
                if state == "lost":
                    lost.set()
                    return
                if monotonic() < renew_at:
                    continue
                renewed = self.renew_lease(
                    job_id,
                    task_id,
                    lease_owner,
                )
                if renewed == "cancelled":
                    durable_cancel.set()
                    return
                if renewed == "renewed":
                    lease_deadline = self.collection_time() + LEASE_DURATION
                    renew_at = monotonic() + RENEW_INTERVAL_SECONDS
                    continue
            except (
                SQLAlchemyError,
                OSError,
                RuntimeError,
            ) as exc:  # A transient storage failure may be retried within the existing lease.
                record_runtime_failure("fund.heartbeat", exc)
                if self.collection_time() >= lease_deadline:
                    lost.set()
                    return
                renew_at = monotonic() + min(
                    DURABLE_SIGNAL_POLL_SECONDS,
                    max((lease_deadline - self.collection_time()).total_seconds(), 0.0),
                )
                continue
            lost.set()
            return


@dataclass
class FundRecoveryLease:
    """A single recovery attempt owns its token, expiry and cancellation signal."""

    database: StrategyDatabase
    collection_time: Callable[[], datetime]
    job_id: str
    owner: str
    cancellation: Event
    until: datetime

    def owns_recovery(self, recovery: Mapping[str, object], now: datetime) -> bool:
        return (
            recovery.get("lease_owner") == self.owner
            and recovery.get("status") in {"running", "cancelling"}
            and not lease_expired(parse_recovery_deadline(recovery.get("lease_until")), now=now)
        )

    def persist_children(self, children: Sequence[Mapping[str, Any]]) -> bool:
        now = self.collection_time()
        with self.database.session() as session:
            job = lock_fund_job(session, self.job_id)
            if job is None:
                self.cancellation.set()
                return False
            checkpoint = parse_fund_checkpoint(job)
            recovery = parse_agent_recovery(checkpoint)
            if (
                not self.owns_recovery(recovery, now)
                or job.cancel_requested
                or recovery.get("status") == "cancelling"
            ):
                self.cancellation.set()
                return False
            lease_until = now + LEASE_DURATION
            recovery.update(
                children=children,
                child_count=len(children),
                attempted=sum(int(item.get("attempted") or 0) for item in children),
                succeeded=sum(int(item.get("succeeded") or 0) for item in children),
                failed=sum(int(item.get("failed") or 0) for item in children),
                lease_until=timestamp_iso(lease_until),
                updated_at=timestamp_iso(now),
            )
            checkpoint["agent_recovery"] = recovery
            job.checkpoint_json = checkpoint
            job.updated_at = now
            self.until = lease_until
            return True

    def cancel_requested(self) -> bool:
        if self.cancellation.is_set():
            return True
        with self.database.session() as session:
            job = session.get(MarketDataCollectionJob, self.job_id)
            if job is None:
                self.cancellation.set()
                return True
            recovery = parse_agent_recovery(parse_fund_checkpoint(job))
            cancelled = job.cancel_requested or recovery.get("status") == "cancelling"
            lease_lost = (
                recovery.get("status") not in {"running", "cancelling"}
                or recovery.get("lease_owner") != self.owner
                or lease_expired(
                    parse_recovery_deadline(recovery.get("lease_until")), now=self.collection_time()
                )
            )
        if cancelled or lease_lost:
            self.cancellation.set()
        return cancelled or lease_lost

    def renew(self) -> bool:
        if self.cancellation.is_set():
            return False
        now = self.collection_time()
        with self.database.session() as session:
            job = lock_fund_job(session, self.job_id)
            if job is None:
                self.cancellation.set()
                return False
            checkpoint = parse_fund_checkpoint(job)
            recovery = parse_agent_recovery(checkpoint)
            if (
                job.cancel_requested
                or recovery.get("status") != "running"
                or recovery.get("lease_owner") != self.owner
                or lease_expired(parse_recovery_deadline(recovery.get("lease_until")), now=now)
            ):
                self.cancellation.set()
                return False
            recovery["lease_until"] = timestamp_iso(now + LEASE_DURATION)
            recovery["updated_at"] = timestamp_iso(now)
            checkpoint["agent_recovery"] = recovery
            job.checkpoint_json = checkpoint
            job.updated_at = now
            return True

    def maintain(self) -> bool:
        """Allow transient database errors only within the last known lease."""
        deadline = parse_freeze_time(self.until, fallback=self.collection_time())
        try:
            renewed = self.renew()
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            # Do not retry here. A later poll can renew before the durable deadline.
            record_runtime_failure("fund.recovery_lease", exc)
            if self.collection_time() < deadline:
                return True
            self.cancellation.set()
            return False
        if not renewed:
            return False
        self.until = self.collection_time() + LEASE_DURATION
        return True

    def cancel(self) -> None:
        now = self.collection_time()
        with self.database.session() as session:
            job = lock_fund_job(session, self.job_id)
            if job is None:
                return
            checkpoint = parse_fund_checkpoint(job)
            previous = parse_agent_recovery(checkpoint)
            if not self.owns_recovery(previous, now):
                return
            checkpoint.pop("publication_candidate", None)
            checkpoint["agent_recovery"] = {
                **previous,
                "status": "cancelled",
                "lease_owner": None,
                "lease_until": None,
                "completed_at": timestamp_iso(now),
                "message": "组合 Agent 缺口补采已取消；已落库 Snapshot 保持不变",
            }
            checkpoint["publication"] = {
                "status": "blocked",
                "error_code": "agent_recovery_cancelled",
                "error_message": "组合补采已取消，可重新启动补采或重新采集后再冻结",
                "updated_at": timestamp_iso(now),
            }
            job.checkpoint_json = checkpoint
            job.updated_at = now
