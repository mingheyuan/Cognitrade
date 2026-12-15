"""Keep the fund parent and its single holdings task on the same lease."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError

from research_system.common.failures import record_runtime_failure
from research_system.common.timeutil import as_aware_utc
from research_system.market_data.collection_publication import parse_freeze_time
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_jobs import lock_fund_job
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase

LEASE_DURATION = timedelta(minutes=3)
RENEW_INTERVAL_SECONDS = 10.0
DURABLE_SIGNAL_POLL_SECONDS = 0.25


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
            except (SQLAlchemyError, OSError, RuntimeError) as exc:  # A transient storage failure may be retried within the existing lease.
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
