"""Apply user-requested fund retries, recovery requests and cancellation under the parent lock."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.market_data.collection_jobs import (
    EQUITY_COLLECTION_JOB_TYPES,
    CollectionJobError,
)
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_jobs import (
    parent_task,
    parse_agent_recovery,
    parse_fund_checkpoint,
    parse_publication_status,
    parse_recovery_children,
)
from research_system.market_data.job_diagnostics import (
    fund_gap_dimensions,
    fund_retryable_scope,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)


def validate_retry(job: MarketDataCollectionJob, checkpoint: Mapping[str, object]) -> dict[str, object]:
    if parse_publication_status(checkpoint) == "published":
        raise CollectionJobError(
            "collection_retry_bundle_frozen",
            "组合 Bundle 已冻结；补采需要创建新的基金采集任务与修订版",
            status_code=409,
        )
    previous = parse_agent_recovery(checkpoint)
    if previous.get("status") in {
        "queued",
        "running",
        "cancelling",
    }:
        raise CollectionJobError(
            "collection_retry_recovery_running",
            "组合 Agent 补采尚未结束，不能同时重试采集槽",
            status_code=409,
        )
    if job.status in {
        CollectionStatus.QUEUED.value,
        CollectionStatus.RUNNING.value,
    }:
        raise CollectionJobError(
            "collection_retry_unavailable",
            "基金持仓扩展任务正在运行，不能重复提交重试",
            status_code=409,
        )
    if job.status not in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.FAILED.value,
        CollectionStatus.PARTIAL.value,
    }:
        raise CollectionJobError(
            "collection_retry_unavailable",
            "基金持仓扩展任务当前状态不允许重试",
            status_code=409,
        )
    return previous


def parse_retry_symbols(checkpoint: Mapping[str, Any], requested_symbols: set[str]) -> set[str]:
    holdings = {
        str(holding.get("symbol") or "").upper()
        for holding in parse_values(checkpoint.get("holdings"))
        if str(holding.get("symbol") or "").strip()
    }
    selected_symbols = requested_symbols or holdings
    unknown_symbols = selected_symbols.difference(holdings)
    if unknown_symbols:
        raise CollectionJobError(
            "collection_retry_scope_invalid",
            "重试范围包含非本基金持仓股票：" + "、".join(sorted(unknown_symbols)),
            status_code=422,
        )
    return selected_symbols


def equity_child_tasks(session: Session, job: MarketDataCollectionJob) -> list[MarketDataCollectionTask]:
    child_ids = list(
        session.scalars(
            select(MarketDataCollectionJob.id).where(
                MarketDataCollectionJob.parent_job_id == job.id,
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
            )
        )
    )
    return (
        list(
            session.scalars(
                select(MarketDataCollectionTask).where(MarketDataCollectionTask.job_id.in_(child_ids))
            )
        )
        if child_ids
        else []
    )


@dataclass
class FundRetry:
    task: MarketDataCollectionTask
    checkpoint: dict[str, object]
    previous_recovery: dict[str, object]
    child_tasks: list[MarketDataCollectionTask]
    symbols: set[str]
    dimensions: set[str]
    scoped: bool


def select_fund_retry(
    session: Session,
    job: MarketDataCollectionJob,
    symbols: set[str],
    dimensions: set[str],
) -> FundRetry:
    checkpoint = parse_fund_checkpoint(job)
    previous = validate_retry(job, checkpoint)
    task = parent_task(session, job.id)
    selected = parse_retry_symbols(checkpoint, symbols)
    return FundRetry(
        task,
        checkpoint,
        previous,
        equity_child_tasks(session, job),
        selected,
        dimensions,
        bool(symbols or dimensions),
    )


def enqueue_fund_retry(
    job: MarketDataCollectionJob,
    retry: FundRetry,
    checkpoint: dict[str, object],
    actor_id: str,
    collection_time: Callable[[], datetime],
) -> None:
    task = retry.task
    previous_recovery = retry.previous_recovery
    child_tasks = retry.child_tasks
    retry_scope = fund_retryable_scope(
        checkpoint=checkpoint,
        child_tasks=child_tasks,
        symbols=retry.symbols,
        dimensions=retry.dimensions,
    )
    if not retry_scope:
        raise CollectionJobError(
            "collection_retry_unavailable",
            (
                "所选股票当前没有可手动重试的 UZI 数据缺口"
                if retry.scoped
                else "基金持仓扩展任务当前没有可重试的 UZI 数据缺口"
            ),
            status_code=409,
        )
    # A scoped retry is an acquisition range, not the whole remaining
    # gap set. Preserve the last exact projection while its candidate
    # is invalidated, including slots that cannot be retried.
    checkpoint["child_missing_by_symbol"] = fund_gap_dimensions(checkpoint, child_tasks=child_tasks)
    checkpoint["retry_scope_by_symbol"] = retry_scope
    checkpoint.pop("publication_candidate", None)
    if previous_recovery:
        checkpoint["agent_recovery"] = {
            **previous_recovery,
            "status": "superseded_by_retry",
            "message": "新一轮 provider 重试已启动，旧组合 Agent 结论不再作为冻结依据",
        }
    checkpoint["publication"] = {
        "status": "blocked",
        "error_code": "collection_retry_pending",
        "error_message": "重试完成并重新计算组合候选前不能冻结",
        "updated_at": timestamp_iso(collection_time()),
    }
    job.checkpoint_json = checkpoint
    now = collection_time()
    task.status = CollectionStatus.QUEUED.value
    task.retryable = True
    task.next_retry_at = None
    task.lease_owner = None
    task.lease_until = None
    task.updated_at = now
    job.status = CollectionStatus.QUEUED.value
    job.cancel_requested = False
    job.error_summary = None
    job.completed_at = None
    job.requested_by = actor_id
    job.updated_at = now


def enqueue_recovery(
    job: MarketDataCollectionJob,
    actor_id: str,
    collection_time: Callable[[], datetime],
) -> list[str]:
    if job.status not in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.FAILED.value,
    }:
        raise CollectionJobError(
            "agent_recovery_not_ready",
            "基金持仓与子股票采集尚未结束，不能启动 Agent 补采",
            status_code=409,
        )
    checkpoint = parse_fund_checkpoint(job)
    if parse_publication_status(checkpoint) == "published":
        raise CollectionJobError(
            "agent_recovery_bundle_frozen",
            "组合 Bundle 已冻结；如需补采请创建新的采集任务",
            status_code=409,
        )
    child_ids = parse_recovery_children(checkpoint)
    if not child_ids:
        raise CollectionJobError(
            "agent_recovery_children_missing",
            "基金任务尚未形成前十大持仓股票采集任务",
            status_code=409,
        )
    recovery = parse_agent_recovery(checkpoint)
    if recovery.get("status") not in {"queued", "running", "cancelling"}:
        now = collection_time()
        checkpoint.pop("publication_candidate", None)
        checkpoint["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_pending",
            "error_message": "前十大持仓 Agent 补采完成前不能冻结",
            "updated_at": timestamp_iso(now),
        }
        checkpoint["agent_recovery"] = {
            "status": "queued",
            "lease_owner": None,
            "lease_until": None,
            "requested_at": timestamp_iso(now),
            "requested_by": actor_id,
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "message": "等待逐只执行 UZI Agent 缺口补采",
        }
        job.checkpoint_json = checkpoint
        job.updated_at = now
    return child_ids


def request_fund_cancellation(
    session: Session,
    job: MarketDataCollectionJob,
    collection_time: Callable[[], datetime],
) -> list[str] | None:
    """None means already settled. An empty child list still requires a local signal."""
    checkpoint = parse_fund_checkpoint(job)
    recovery = parse_agent_recovery(checkpoint)
    if recovery.get("status") in {"queued", "running"}:
        now = collection_time()
        recovery.update(
            status="cancelling",
            cancel_requested_at=timestamp_iso(now),
            message="正在取消组合 Agent 缺口补采",
        )
        checkpoint["agent_recovery"] = recovery
        job.checkpoint_json = checkpoint
        job.updated_at = now
        return parse_recovery_children(checkpoint)
    if job.status in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.FAILED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.CANCELLED.value,
    }:
        return None
    child_ids = list(
        session.scalars(
            select(MarketDataCollectionJob.id).where(
                MarketDataCollectionJob.parent_job_id == job.id,
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                MarketDataCollectionJob.status.in_(
                    (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)
                ),
            )
        )
    )
    job.cancel_requested = True
    job.updated_at = collection_time()
    return child_ids
