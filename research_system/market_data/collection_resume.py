"""Select durable equity jobs for restart before submitting any background work."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session

from research_system.common.timeutil import timestamp_iso
from research_system.market_data import collection_leases, collection_store
from research_system.market_data.collection_jobs import EQUITY_COLLECTION_JOB_TYPES
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSubscription,
)

_ACTIVE = (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)


def lock_for_resume(session: Session, job: MarketDataCollectionJob) -> bool:
    locked = session.execute(
        update(MarketDataCollectionJob)
        .where(
            MarketDataCollectionJob.id == job.id,
            MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
        )
        .values(updated_at=MarketDataCollectionJob.updated_at)
    )
    if cast(CursorResult[tuple[()]], locked).rowcount != 1:
        return False
    session.refresh(job)
    return True


def active_root_jobs(session: Session, *, cancelled: bool) -> list[MarketDataCollectionJob]:
    # Fund expansion resumes its own children. Dispatching them here as well
    # could run the same provider request twice after a restart.
    return list(session.scalars(
        select(MarketDataCollectionJob).where(
            MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
            MarketDataCollectionJob.parent_job_id.is_(None),
            MarketDataCollectionJob.status.in_(_ACTIVE),
            MarketDataCollectionJob.cancel_requested.is_(cancelled),
        )
    ))


def finalize_cancelled_job(
    session: Session,
    job: MarketDataCollectionJob,
    *,
    now: datetime,
) -> None:
    tasks = list(
        session.scalars(
            select(MarketDataCollectionTask).where(
                MarketDataCollectionTask.job_id == job.id
            )
        )
    )
    for task in tasks:
        if task.status not in {
            CollectionStatus.QUEUED.value,
            CollectionStatus.RUNNING.value,
        }:
            continue
        task.status = CollectionStatus.CANCELLED.value
        task.retryable = False
        task.next_retry_at = None
        task.last_error_code = "collection_cancelled"
        task.last_error_message = "采集任务已取消"
        task.lease_owner = None
        task.lease_until = None
        task.updated_at = now
        task.completed_at = now
    job.status = CollectionStatus.CANCELLED.value
    job.lease_owner = None
    job.lease_until = None
    job.updated_at = now
    job.completed_at = now
    collection_store.set_job_progress(job, tasks)


def reconcile_terminal_job_tasks(session: Session, *, now: datetime) -> None:
    """Repair active task rows left behind by an older terminal job.

    A terminal job is never resumed implicitly.  Its orphaned queued/running
    tasks are instead made terminal so API progress and retry eligibility
    reflect durable state after a service restart.
    """

    jobs = list(
        session.scalars(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                MarketDataCollectionJob.status.in_(
                    {
                        CollectionStatus.FAILED.value,
                        CollectionStatus.PARTIAL.value,
                        CollectionStatus.CANCELLED.value,
                    }
                ),
                MarketDataCollectionJob.id.in_(
                    select(MarketDataCollectionTask.job_id).where(
                        MarketDataCollectionTask.status.in_(
                            {
                                CollectionStatus.QUEUED.value,
                                CollectionStatus.RUNNING.value,
                            }
                        )
                    )
                ),
            )
        )
    )
    for job in jobs:
        locked_job = collection_store.lock_equity_job(session, job.id)
        if locked_job is None or locked_job.status not in {
            CollectionStatus.FAILED.value,
            CollectionStatus.PARTIAL.value,
            CollectionStatus.CANCELLED.value,
        }:
            continue
        settle_orphaned_tasks(session, locked_job, now=now)


def settle_orphaned_tasks(session: Session, job: MarketDataCollectionJob, *, now: datetime) -> None:
    tasks = list(
        session.scalars(
            select(MarketDataCollectionTask).where(
                MarketDataCollectionTask.job_id == job.id
            )
        )
    )
    active_tasks = [
        task
        for task in tasks
        if task.status
        in {CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value}
    ]
    if not active_tasks:
        return
    cancelled = job.status == CollectionStatus.CANCELLED.value
    for task in active_tasks:
        task.status = (
            CollectionStatus.CANCELLED.value
            if cancelled
            else CollectionStatus.FAILED.value
        )
        task.retryable = (
            not cancelled and task.attempt_count < task.max_attempts
        )
        task.next_retry_at = None
        task.last_error_code = (
            "collection_cancelled"
            if cancelled
            else "terminal_job_task_reconciled"
        )
        task.last_error_message = (
            "采集任务已取消"
            if cancelled
            else "服务启动时发现所属作业已终态化，已将遗留活动任务标记为失败"
        )
        task.lease_owner = None
        task.lease_until = None
        task.updated_at = now
        task.completed_at = now
    job.lease_owner = None
    job.lease_until = None
    job.updated_at = now
    job.completed_at = job.completed_at or now
    collection_store.set_job_progress(job, tasks)


def subscription_authorized(session: Session, job: MarketDataCollectionJob, enabled: bool) -> bool:
    subscription = session.get(MarketDataSubscription, job.subscription_id) if job.subscription_id else None
    return bool(
        enabled
        and subscription is not None
        and subscription.enabled
        and subscription.tenant_id == job.tenant_id
        and subscription.user_id == job.user_id
    )


def cancel_disabled_subscription(session: Session, job: MarketDataCollectionJob, *, now: datetime) -> None:
    job.status = CollectionStatus.CANCELLED.value
    job.cancel_requested = True
    job.lease_owner = None
    job.lease_until = None
    job.error_summary = "subscription job not resumed because global or per-symbol opt-in is disabled"
    job.updated_at = now
    job.completed_at = now
    session.query(MarketDataCollectionTask).filter(
        MarketDataCollectionTask.job_id == job.id,
        MarketDataCollectionTask.status.in_(
            (
                CollectionStatus.QUEUED.value,
                CollectionStatus.RUNNING.value,
            )
        ),
    ).update(
        {
            "status": CollectionStatus.CANCELLED.value,
            "lease_owner": None,
            "lease_until": None,
            "updated_at": now,
            "completed_at": now,
        },
        synchronize_session=False,
    )


def requeue_job(session: Session, job: MarketDataCollectionJob) -> None:
    if job.status == CollectionStatus.RUNNING.value:
        job.status = CollectionStatus.QUEUED.value
        job.lease_owner = None
        job.lease_until = None
        job.updated_at = datetime.now(UTC)
    session.query(MarketDataCollectionTask).filter(
        MarketDataCollectionTask.job_id == job.id,
        MarketDataCollectionTask.status == CollectionStatus.RUNNING.value,
    ).update(
        {
            "status": CollectionStatus.QUEUED.value,
            "lease_owner": None,
            "lease_until": None,
        },
        synchronize_session=False,
    )


def prepare_resume(
    session: Session, *, now: datetime, resume_subscription_jobs: bool,
) -> tuple[list[str], list[str]]:
    reconcile_terminal_job_tasks(session, now=now)
    for job in active_root_jobs(session, cancelled=True):
        if lock_for_resume(session, job) and job.status in _ACTIVE and job.cancel_requested:
            finalize_cancelled_job(session, job, now=now)
    resumable_jobs: list[MarketDataCollectionJob] = []
    for job in active_root_jobs(session, cancelled=False):
        if not lock_for_resume(session, job) or job.status not in _ACTIVE or job.cancel_requested:
            continue
        if job.status == CollectionStatus.RUNNING.value and not collection_leases.lease_expired(job.lease_until, now=now):
            continue
        if job.origin == "subscription" and not subscription_authorized(session, job, resume_subscription_jobs):
            cancel_disabled_subscription(session, job, now=now)
            continue
        requeue_job(session, job)
        resumable_jobs.append(job)
    job_ids = [job.id for job in resumable_jobs]
    terminal_jobs = list(
        session.scalars(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.job_type.in_(
                    EQUITY_COLLECTION_JOB_TYPES
                ),
                MarketDataCollectionJob.parent_job_id.is_(None),
                MarketDataCollectionJob.status.in_(
                    (
                        CollectionStatus.SUCCEEDED.value,
                        CollectionStatus.PARTIAL.value,
                        CollectionStatus.FAILED.value,
                    )
                ),
            )
        )
    )
    return job_ids, [job.id for job in terminal_jobs]


def parse_recovery_checkpoint(job: MarketDataCollectionJob, *, now: datetime) -> bool:
    checkpoint = dict(job.checkpoint_json or {})
    recovery = dict(checkpoint.get("agent_recovery") or {})
    status = str(recovery.get("status") or "")
    if job.cancel_requested or status == "cancelling":
        checkpoint.pop("publication_candidate", None)
        recovery.update(
            {
                "status": "cancelled",
                "lease_owner": None,
                "lease_until": None,
                "completed_at": timestamp_iso(now),
                "message": "服务重启时完成 Agent 补采取消",
            }
        )
        checkpoint["agent_recovery"] = recovery
        checkpoint["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_cancelled",
            "error_message": "Agent 补采已取消，可重新启动补采或重新采集后再冻结",
            "updated_at": timestamp_iso(now),
        }
        job.checkpoint_json = checkpoint
        job.updated_at = now
        return False
    if (
        status not in {"queued", "running"}
        or dict(checkpoint.get("publication") or {}).get("status")
        == "published"
    ):
        return False
    if status == "running" and not collection_leases.lease_expired(
        recovery.get("lease_until"), now=now
    ):
        return False
    recovery.update(
        {
            "status": "queued",
            "lease_owner": None,
            "lease_until": None,
            "resumed_at": timestamp_iso(now),
            "message": "服务重启后继续执行 UZI Agent 缺口补采",
        }
    )
    checkpoint["agent_recovery"] = recovery
    job.checkpoint_json = checkpoint
    job.updated_at = now
    return True


def prepare_agent_resume(session: Session, normalized_ids: list[str], *, now: datetime) -> list[str]:
    jobs = list(
        session.scalars(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.id.in_(normalized_ids),
                MarketDataCollectionJob.job_type.in_(
                    EQUITY_COLLECTION_JOB_TYPES
                ),
            )
        )
    )
    return [
        job.id for job in jobs
        if lock_for_resume(session, job) and parse_recovery_checkpoint(job, now=now)
    ]
