"""Select fund work under database locks, dispatching only after commit."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypedDict

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.timeutil import timestamp_iso
from research_system.contracts.collection_jobs import CollectionJobProgress
from research_system.market_data import fund_collection_jobs
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_leases import (
    lease_expired,
    parse_recovery_deadline,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSubscription,
)

_ACTIVE = (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)
_TERMINAL = (
    CollectionStatus.SUCCEEDED.value,
    CollectionStatus.PARTIAL.value,
    CollectionStatus.FAILED.value,
)


class ChildCancellation(TypedDict):
    job_id: str
    tenant_id: str
    user_id: str
    actor_id: str


class FundRecovery(ChildCancellation):
    child_ids: list[str]


@dataclass
class FundResumePlan:
    job_ids: list[str] = field(default_factory=list)
    recoveries: list[FundRecovery] = field(default_factory=list)
    cancellations: list[ChildCancellation] = field(default_factory=list)
    child_ids: list[str] = field(default_factory=list)


def locked_fund_jobs(
    session: Session,
    statuses: tuple[str, ...],
    *,
    cancelled: bool,
) -> Iterator[MarketDataCollectionJob]:
    listed = list(
        session.scalars(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.job_type == fund_collection_jobs.FUND_HOLDING_JOB_TYPE,
                MarketDataCollectionJob.status.in_(statuses),
                MarketDataCollectionJob.cancel_requested.is_(cancelled),
            )
        )
    )
    for candidate in listed:
        # A different worker may own or have settled a job between selection and locking.
        job = fund_collection_jobs.lock_fund_job(session, candidate.id)
        if job is not None and job.status in statuses and bool(job.cancel_requested) == cancelled:
            yield job


def parse_recovery_checkpoint(
    job: MarketDataCollectionJob,
) -> tuple[dict[str, object], dict[str, object]]:
    checkpoint = dict(job.checkpoint_json or {})
    return checkpoint, dict(checkpoint.get("agent_recovery") or {})


def parse_recovery_children(checkpoint: Mapping[str, Any]) -> list[str]:
    return [
        str(child_id)
        for child_id in list(checkpoint.get("child_job_ids") or [])
        if str(child_id).strip()
    ]


def finalize_cancelled_parent(
    session: Session,
    job: MarketDataCollectionJob,
    *,
    now: datetime,
    reason: str,
) -> None:
    task = fund_collection_jobs.parent_task(session, job.id)
    session.refresh(task)
    checkpoint, recovery = parse_recovery_checkpoint(job)
    if recovery.get("status") in {"queued", "running", "cancelling"}:
        recovery.update(
            {
                "status": "cancelled",
                "lease_owner": None,
                "lease_until": None,
                "completed_at": timestamp_iso(now),
                "message": "服务重启时完成已持久化的组合取消",
            }
        )
        checkpoint["agent_recovery"] = recovery
        checkpoint.pop("publication_candidate", None)
        checkpoint["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_cancelled",
            "error_message": "组合补采已取消",
            "updated_at": timestamp_iso(now),
        }
        job.checkpoint_json = checkpoint
    job.status = CollectionStatus.CANCELLED.value
    job.cancel_requested = True
    job.lease_owner = None
    job.lease_until = None
    job.error_summary = reason
    job.progress_json = CollectionJobProgress(
        completed=1,
        total=1,
        by_status={CollectionStatus.CANCELLED.value: 1},
    ).to_db()
    job.updated_at = now
    job.completed_at = now
    task.status = CollectionStatus.CANCELLED.value
    task.retryable = False
    task.next_retry_at = None
    task.lease_owner = None
    task.lease_until = None
    task.updated_at = now
    task.completed_at = now
    fund_collection_jobs.cancel_linked_active_children(
        session,
        parent_job_id=job.id,
        now=now,
        reason=reason,
    )


def subscription_enabled(session: Session, job: MarketDataCollectionJob, global_opt_in: bool) -> bool:
    subscription = (
        session.get(MarketDataSubscription, job.subscription_id) if job.subscription_id else None
    )
    return bool(
        global_opt_in
        and subscription is not None
        and subscription.enabled
        and subscription.tenant_id == job.tenant_id
        and subscription.user_id == job.user_id
    )


def running_with_lease(row: MarketDataCollectionJob | MarketDataCollectionTask, now: datetime) -> bool:
    return row.status == CollectionStatus.RUNNING.value and not lease_expired(row.lease_until, now=now)


def requeue_parent(
    session: Session,
    job: MarketDataCollectionJob,
    *,
    now: datetime,
    resume_subscription_jobs: bool,
) -> bool:
    task = fund_collection_jobs.parent_task(session, job.id)
    session.refresh(task)
    if job.origin == "subscription" and not subscription_enabled(session, job, resume_subscription_jobs):
        finalize_cancelled_parent(
            session,
            job,
            now=now,
            reason="subscription job not resumed because global or per-symbol opt-in is disabled",
        )
        return False
    if running_with_lease(job, now) or running_with_lease(task, now):
        return False
    job.status = CollectionStatus.QUEUED.value
    job.lease_owner = None
    job.lease_until = None
    job.updated_at = now
    if task.status == CollectionStatus.RUNNING.value:
        task.status = CollectionStatus.QUEUED.value
        task.lease_owner = None
        task.lease_until = None
        task.updated_at = now
    return True


def select_recovery(job: MarketDataCollectionJob, plan: FundResumePlan, now: datetime) -> None:
    checkpoint, recovery = parse_recovery_checkpoint(job)
    status = recovery.get("status")
    if status == "cancelling":
        child_ids = parse_recovery_children(checkpoint)
        plan.child_ids.extend(child_ids)
        plan.cancellations.extend(
            ChildCancellation(
                job_id=child_id,
                tenant_id=job.tenant_id,
                user_id=job.user_id,
                actor_id=str(recovery.get("requested_by") or job.requested_by or "system"),
            )
            for child_id in child_ids
        )
        recovery.update(
            status="cancelled",
            lease_owner=None,
            lease_until=None,
            completed_at=timestamp_iso(now),
            message="服务重启时完成组合 Agent 补采取消",
        )
    elif status in {"queued", "running"}:
        if parse_publication_status(checkpoint) == "published":
            return
        if status == "running" and not lease_expired(
            parse_recovery_deadline(recovery.get("lease_until")), now=now
        ):
            return
        child_ids = parse_recovery_children(checkpoint)
        if not child_ids:
            recovery.update(
                status="failed",
                completed_at=timestamp_iso(now),
                error_code="agent_recovery_children_missing",
                message="服务重启后未找到持久化子任务，无法继续组合补采",
            )
            checkpoint["agent_recovery"] = recovery
            job.checkpoint_json = checkpoint
            return
        recovery.update(
            status="queued",
            lease_owner=None,
            lease_until=None,
            resumed_at=timestamp_iso(now),
            message="服务重启后继续逐只执行 UZI Agent 缺口补采",
        )
        plan.child_ids.extend(child_ids)
        plan.recoveries.append(
            FundRecovery(
                job_id=job.id,
                tenant_id=job.tenant_id,
                user_id=job.user_id,
                actor_id=str(recovery.get("requested_by") or job.requested_by or "system"),
                child_ids=child_ids,
            )
        )
    else:
        return
    checkpoint["agent_recovery"] = recovery
    job.checkpoint_json = checkpoint
    job.updated_at = now


def parse_publication_status(checkpoint: Mapping[str, Any]) -> object:
    return dict(checkpoint.get("publication") or {}).get("status")


def select_pending(session: Session, *, now: datetime, resume_subscription_jobs: bool) -> FundResumePlan:
    plan = FundResumePlan()
    for job in locked_fund_jobs(session, _ACTIVE, cancelled=True):
        finalize_cancelled_parent(session, job, now=now, reason="服务重启时完成已持久化的基金采集取消")
    for job in locked_fund_jobs(session, _ACTIVE, cancelled=False):
        if requeue_parent(session, job, now=now, resume_subscription_jobs=resume_subscription_jobs):
            plan.job_ids.append(job.id)
    for job in locked_fund_jobs(session, _TERMINAL, cancelled=False):
        select_recovery(job, plan, now)
    return plan
