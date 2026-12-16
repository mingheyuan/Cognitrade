"""Apply collection controls while the coordinator holds the job and worker locks."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import parse_record
from research_system.common.timeutil import timestamp_iso
from research_system.market_data import collection_resume, collection_store
from research_system.market_data.collection_jobs import (
    CollectionJobError,
    parse_symbols,
)
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)


def parse_retry_scope(
    symbols: list[str] | None, dimensions: list[str] | None, registry: DimensionRegistry,
) -> tuple[set[str], set[str]]:
    requested_symbols = set(parse_symbols(symbols)) if symbols is not None else set()
    requested_dimensions = {
        str(dimension or "").strip()
        for dimension in dimensions
        if str(dimension or "").strip()
    } if dimensions is not None else set()
    unknown_dimensions = requested_dimensions.difference(
        registry.dimension_ids
    )
    if unknown_dimensions:
        raise CollectionJobError(
            "collection_retry_scope_invalid",
            "重试范围包含未知维度：" + "、".join(sorted(unknown_dimensions)),
            status_code=422,
        )
    return requested_symbols, requested_dimensions


def select_retry_tasks(
    session: Session,
    job: MarketDataCollectionJob,
    requested_symbols: set[str],
    requested_dimensions: set[str],
) -> list[MarketDataCollectionTask]:
    failed_query = select(MarketDataCollectionTask).where(
        MarketDataCollectionTask.job_id == job.id,
        MarketDataCollectionTask.status.in_(
            (CollectionStatus.FAILED.value, CollectionStatus.PARTIAL.value)
        ),
    )
    if requested_symbols:
        failed_query = failed_query.where(
            MarketDataCollectionTask.symbol.in_(requested_symbols)
        )
    if requested_dimensions:
        failed_query = failed_query.where(
            MarketDataCollectionTask.dimension.in_(requested_dimensions)
        )
    failed = list(session.scalars(failed_query))
    retryable = [
        task
        for task in failed
        if task.retryable and task.attempt_count < task.max_attempts
    ]
    if not retryable:
        raise CollectionJobError(
            "collection_retry_unavailable",
            "没有可重试的 UZI 原生失败维度；扩展审计提示不需要重采",
            status_code=409,
        )
    return retryable


def requeue_failed_tasks(
    session: Session,
    job: MarketDataCollectionJob,
    actor_id: str,
    requested_symbols: set[str],
    requested_dimensions: set[str],
) -> None:
    checkpoint = parse_record(job.checkpoint_json)
    if parse_record(checkpoint.get("publication")).get("status") == "published":
        raise CollectionJobError(
            "collection_retry_bundle_frozen",
            "Bundle 已冻结；补采需要创建新的采集任务与 Bundle 修订版",
            status_code=409,
        )
    previous_recovery = parse_record(checkpoint.get("agent_recovery"))
    if previous_recovery.get("status") in {
        "queued",
        "running",
        "cancelling",
    }:
        raise CollectionJobError(
            "collection_retry_recovery_running",
            "Agent 补采尚未结束，不能同时重试采集槽",
            status_code=409,
        )
    retryable = select_retry_tasks(session, job, requested_symbols, requested_dimensions)
    now = datetime.now(UTC)
    checkpoint.pop("publication_candidate", None)
    if previous_recovery:
        checkpoint["agent_recovery"] = {
            **previous_recovery,
            "status": "superseded_by_retry",
            "message": "新一轮 provider 重试已启动，旧 Agent 补采结论不再作为冻结依据",
        }
    checkpoint["publication"] = {
        "status": "blocked",
        "error_code": "collection_retry_pending",
        "error_message": "重试完成并重新计算候选前不能冻结",
        "updated_at": timestamp_iso(now),
    }
    job.checkpoint_json = checkpoint
    for task in retryable:
        task.status = CollectionStatus.QUEUED.value
        task.next_retry_at = None
        task.lease_owner = None
        task.lease_until = None
        task.completed_at = None
        task.checkpoint_json = {}
        task.updated_at = now
    job.status = CollectionStatus.QUEUED.value
    job.cancel_requested = False
    job.error_summary = None
    job.completed_at = None
    job.requested_by = actor_id
    job.updated_at = now
    tasks = list(
        session.scalars(
            select(MarketDataCollectionTask).where(
                MarketDataCollectionTask.job_id == job.id
            )
        )
    )
    collection_store.set_job_progress(job, tasks)


def request_cancellation(session: Session, job: MarketDataCollectionJob) -> bool:
    """Return whether the coordinator must signal a worker after commit."""
    checkpoint = parse_record(job.checkpoint_json)
    recovery = parse_record(checkpoint.get("agent_recovery"))
    if recovery.get("status") in {"queued", "running"}:
        now = datetime.now(UTC)
        recovery.update(
            {
                "status": "cancelling",
                "cancel_requested_at": timestamp_iso(now),
                "message": "正在取消 Agent 缺口补采",
            }
        )
        checkpoint["agent_recovery"] = recovery
        job.checkpoint_json = checkpoint
        job.updated_at = now
        return True
    if job.status in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.FAILED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.CANCELLED.value,
    }:
        return False
    now = datetime.now(UTC)
    job.cancel_requested = True
    collection_resume.finalize_cancelled_job(session, job, now=now)
    return True


def queue_agent_recovery(
    job: MarketDataCollectionJob, actor_id: str, registry: DimensionRegistry,
) -> None:
    if job.status not in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.FAILED.value,
    }:
        raise CollectionJobError(
            "agent_recovery_not_ready",
            "采集任务尚未结束，不能启动 Agent 补采",
            status_code=409,
        )
    if (
        set(job.dimensions_json or []) != set(registry.dimension_ids)
        and job.parent_job_id is None
    ):
        raise CollectionJobError(
            "agent_recovery_requires_full_uzi_job",
            "独立 Agent 完整性补采只适用于 22 维完整任务；单维任务请使用失败重试",
            status_code=409,
        )
    checkpoint = parse_record(job.checkpoint_json)
    if parse_record(checkpoint.get("publication")).get("status") == "published":
        raise CollectionJobError(
            "agent_recovery_bundle_frozen",
            "Bundle 已冻结；如需补采请创建新的采集任务与 Bundle 修订版",
            status_code=409,
        )
    recovery = parse_record(checkpoint.get("agent_recovery"))
    if recovery.get("status") not in {"queued", "running", "cancelling"}:
        now = datetime.now(UTC)
        checkpoint.pop("publication_candidate", None)
        checkpoint["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_pending",
            "error_message": "Agent 补采完成并重新核查前不能冻结",
            "updated_at": timestamp_iso(now),
        }
        checkpoint["agent_recovery"] = {
            "status": "queued",
            "requested_at": timestamp_iso(now),
            "requested_by": actor_id,
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "message": "等待执行 UZI Agent 缺口补采",
        }
        job.checkpoint_json = checkpoint
        job.updated_at = now
