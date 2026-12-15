"""Settle market-data acquisition tasks and release their durable leases."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.market_data.collection_leases import CollectionLeases
from research_system.market_data.collection_publication import (
    CollectionPublication,
    FreezeReference,
)
from research_system.market_data.collection_requests import CollectionPhase
from research_system.market_data.collection_store import set_job_progress
from research_system.market_data.collection_tasks import (
    collection_failure_details,
    date_range,
)
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.persistence.database import StrategyDatabase

_ACTIVE = {CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value}


def job_tasks(session: Session, job_id: str) -> list[MarketDataCollectionTask]:
    return list(session.scalars(
        select(MarketDataCollectionTask).where(MarketDataCollectionTask.job_id == job_id)
    ))


def cancel_pending_task(task: MarketDataCollectionTask) -> None:
    task.status = CollectionStatus.CANCELLED.value
    task.retryable = False
    task.next_retry_at = None
    task.last_error_code = "collection_cancelled"
    task.last_error_message = "采集任务已取消"
    task.lease_owner = None
    task.lease_until = None


def settle_collection_tasks(tasks: list[MarketDataCollectionTask], cancelled: bool, now: datetime) -> str:
    if cancelled:
        for task in tasks:
            if task.status in _ACTIVE:
                cancel_pending_task(task)
                task.updated_at = now
                task.completed_at = now
        return CollectionStatus.CANCELLED.value
    if tasks and all(task.status == CollectionStatus.SUCCEEDED.value for task in tasks):
        return CollectionStatus.SUCCEEDED.value
    if any(task.status in {CollectionStatus.SUCCEEDED.value, CollectionStatus.PARTIAL.value} for task in tasks):
        return CollectionStatus.PARTIAL.value
    return CollectionStatus.FAILED.value


def release_job(job: MarketDataCollectionJob, now: datetime) -> None:
    job.lease_owner = None
    job.lease_until = None
    job.updated_at = now
    job.completed_at = now


@dataclass(frozen=True, slots=True)
class TaskFailure:
    code: str
    message: str
    retryable: bool

    def record_missing_days(
        self, session: Session, task: MarketDataCollectionTask, stage: str, now: datetime,
    ) -> None:
        attempt = task.attempt_count
        existing = set(session.scalars(
            select(MarketDataCollectionTaskResult.as_of_date).where(
                MarketDataCollectionTaskResult.task_id == task.id,
                MarketDataCollectionTaskResult.attempt == attempt,
            )
        ))
        finished_dates: list[str] = []
        for as_of in date_range(task.start_date, task.end_date):
            finished_dates.append(as_of.isoformat())
            if as_of not in existing:
                session.add(MarketDataCollectionTaskResult(
                    task_id=task.id, as_of_date=as_of, attempt=attempt, status="failed",
                    provider_status=f"{stage}_error", error_code=self.code, error_message=self.message,
                    retryable=self.retryable, started_at=now,
                ))
        task.checkpoint_json = {"attempt": attempt, "finished_dates": finished_dates}

    def mark_failed(self, task: MarketDataCollectionTask, now: datetime) -> None:
        task.status = CollectionStatus.FAILED.value
        task.retryable = self.retryable
        task.last_error_code = self.code
        task.last_error_message = self.message
        task.next_retry_at = (
            now + timedelta(seconds=min(60, 2 ** max(1, task.attempt_count)))
            if self.retryable and task.attempt_count < task.max_attempts
            else None
        )
        task.lease_owner = None
        task.lease_until = None
        task.updated_at = now
        task.completed_at = now


@dataclass
class CollectionSettlement:
    database: StrategyDatabase
    leases: CollectionLeases
    publication: CollectionPublication
    await_freeze: Callable[[str, FreezeReference, bool], CollectionPhase]

    def checkpoint_sources(self, job_id: str, *, worker_id: str) -> bool:
        with self.database.session() as session:
            if not self.leases.fence_collection_worker(session, job_id, worker_id, allow_cancel_requested=True):
                return False
            job = cast(MarketDataCollectionJob, session.get(MarketDataCollectionJob, job_id))
            set_job_progress(job, job_tasks(session, job_id))
            job.updated_at = datetime.now(UTC)
            return True

    def finish_job(
        self, job_id: str, *, cancelled: bool = False, worker_id: str | None = None,
    ) -> CollectionPhase:
        with self.database.session() as session:
            if worker_id is not None and not self.leases.fence_collection_worker(
                session, job_id, worker_id, allow_cancel_requested=True,
            ):
                return CollectionPhase.RELEASED
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return CollectionPhase.RELEASED
            tasks = job_tasks(session, job.id)
            now = datetime.now(UTC)
            was_cancelled = cancelled or job.cancel_requested
            final_status = settle_collection_tasks(tasks, was_cancelled, now)
            archive_progress = set_job_progress(job, tasks)
            if (
                final_status == CollectionStatus.SUCCEEDED.value
                and archive_progress is not None
                and archive_progress.failed_at_deadline
            ):
                final_status = CollectionStatus.PARTIAL.value
                if not job.error_summary:
                    job.error_summary = "research_archive_deadline_exceeded"
            publish_when_complete = bool(job.publish_when_complete and not was_cancelled)
            job.status = final_status
            release_job(job, now)
        # Refresh after commitment even on cancellation, so the previous proposal cannot survive.
        candidate = self.publication.refresh_candidate(job_id)
        if was_cancelled:
            return CollectionPhase.CANCELLED
        if candidate is None:
            return CollectionPhase.FAILED
        return self.await_freeze(job_id, candidate, publish_when_complete)

    def cancel_task(self, task_id: str, *, job_id: str, worker_id: str) -> None:
        with self.database.session() as session:
            if not self.leases.fence_collection_worker(session, job_id, worker_id, allow_cancel_requested=True):
                return
            task = session.get(MarketDataCollectionTask, task_id)
            if task is None or task.status != CollectionStatus.RUNNING.value or task.lease_owner != worker_id:
                return
            cancel_pending_task(task)
            task.updated_at = datetime.now(UTC)
            task.completed_at = datetime.now(UTC)

    def fail_task(
        self, task_id: str, exc: Exception, *, stage: str, job_id: str, worker_id: str,
    ) -> None:
        failure = TaskFailure(*collection_failure_details(exc, stage=stage))
        with self.database.session() as session:
            if not self.leases.fence_collection_worker(session, job_id, worker_id):
                return
            task = session.get(MarketDataCollectionTask, task_id)
            if task is None or task.status != CollectionStatus.RUNNING.value or task.lease_owner != worker_id:
                return
            now = datetime.now(UTC)
            failure.record_missing_days(session, task, stage, now)
            failure.mark_failed(task, now)

    def fail_job(self, job_id: str, exc: Exception, *, worker_id: str | None = None) -> None:
        failure = TaskFailure(*collection_failure_details(exc, stage="worker"))
        with self.database.session() as session:
            if worker_id is not None and not self.leases.fence_collection_worker(
                session, job_id, worker_id, allow_cancel_requested=True,
            ):
                return
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return
            now = datetime.now(UTC)
            tasks = job_tasks(session, job.id)
            if job.cancel_requested:
                job.status = settle_collection_tasks(tasks, True, now)
                job.error_summary = "collection_cancelled: collection job was cancelled"
            else:
                for task in tasks:
                    if task.status in _ACTIVE:
                        failure.mark_failed(task, now)
                job.status = CollectionStatus.FAILED.value
                job.error_summary = f"{failure.code}: {failure.message}"
            set_job_progress(job, tasks)
            release_job(job, now)
