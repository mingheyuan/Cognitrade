"""Project the fund parent, its sole task and the user's linked equity evidence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.timeutil import timestamp_iso
from research_system.contracts.collection_jobs import CollectionJobProgress
from research_system.market_data.collection_queries import (
    MAX_COLLECTION_CONCURRENCY,
    MIN_COLLECTION_CONCURRENCY,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_jobs import (
    parent_task,
    parse_fund_checkpoint,
    parse_job_scope,
)
from research_system.market_data.fund_collection_publication import publication_fields
from research_system.market_data.fund_collection_recovery import parse_holdings
from research_system.market_data.fund_collection_results import parse_child_ids
from research_system.market_data.job_diagnostics import (
    fund_gap_dimensions,
    project_fund_parent_status,
    summarize_fund_portfolio,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)


class ProjectProfileGaps(Protocol):
    def __call__(
        self,
        session: Session,
        job: MarketDataCollectionJob,
        checkpoint: Mapping[str, object],
        *,
        registry: DimensionRegistry,
    ) -> Mapping[str, Any]: ...


def linked_stock_evidence(
    session: Session,
    job: MarketDataCollectionJob,
) -> tuple[list[MarketDataCollectionTask], list[MarketDataCollectionTaskResult]]:
    child_tasks = list(
        session.scalars(
            select(MarketDataCollectionTask)
            .join(
                MarketDataCollectionJob,
                MarketDataCollectionTask.job_id == MarketDataCollectionJob.id,
            )
            .where(
                MarketDataCollectionJob.parent_job_id == job.id,
                MarketDataCollectionJob.tenant_id == job.tenant_id,
                MarketDataCollectionJob.user_id == job.user_id,
            )
        )
    )
    child_results = (
        list(
            session.scalars(
                select(MarketDataCollectionTaskResult).where(
                    MarketDataCollectionTaskResult.task_id.in_(
                        [row.id for row in child_tasks]
                    )
                )
            )
        )
        if child_tasks
        else []
    )
    return child_tasks, child_results


def fund_task_detail(task: MarketDataCollectionTask) -> dict[str, object]:
    return {
        "id": task.id,
        "symbol": task.symbol,
        "market": task.market,
        "dimension_id": task.dimension,
        "start_date": task.start_date.isoformat(),
        "end_date": task.end_date.isoformat(),
        "status": task.status,
        "attempt_count": task.attempt_count,
        "max_attempts": task.max_attempts,
        "retryable": task.retryable,
        "next_retry_at": timestamp_iso(task.next_retry_at),
        "error_code": task.last_error_code,
        "error_message": task.last_error_message,
    }


def fund_job_payload(
    session: Session,
    job: MarketDataCollectionJob,
    registry: DimensionRegistry,
    project: ProjectProfileGaps,
) -> dict[str, object]:
    task = parent_task(session, job.id)
    checkpoint = project(session, job, parse_fund_checkpoint(job), registry=registry)
    # Polling and direct reads must both include retryable gaps in the same slots.
    child_tasks, child_results = linked_stock_evidence(session, job)
    portfolio_summary = summarize_fund_portfolio(
        checkpoint=checkpoint,
        child_tasks=child_tasks,
        child_results=child_results,
        dimensions_per_holding=len(registry.dimension_ids),
        dimension_ids=registry.dimension_ids,
        top_n=10,
    )
    strict_missing = fund_gap_dimensions(checkpoint, child_tasks=child_tasks)
    expanded_holdings = [
        {
            **holding,
            "missing_dimensions": list(
                strict_missing.get(str(holding.get("symbol") or "").upper(), [])
            ),
        }
        for holding in parse_holdings(checkpoint)
    ]
    symbols, dimensions = parse_job_scope(job)
    return {
        "id": job.id,
        "job_id": job.id,
        "job_type": job.job_type,
        "parent_job_id": job.parent_job_id,
        "origin": job.origin,
        "subscription_id": job.subscription_id,
        "mode": job.mode,
        "status": project_fund_parent_status(
            status=job.status,
            checkpoint=checkpoint,
            child_tasks=child_tasks,
        ),
        "asset_family": "fund",
        "top_n": 10,
        "symbols": symbols,
        "dimensions": dimensions,
        "start_date": job.start_date.isoformat(),
        "end_date": job.end_date.isoformat(),
        "max_concurrency": max(
            MIN_COLLECTION_CONCURRENCY,
            min(int(job.max_concurrency), MAX_COLLECTION_CONCURRENCY),
        ),
        "publish_when_complete": job.publish_when_complete,
        "progress": CollectionJobProgress.from_db(job.progress_json).public_payload(),
        "portfolio_summary": portfolio_summary,
        "checkpoint": checkpoint,
        "agent_recovery": checkpoint.get("agent_recovery"),
        **publication_fields(job, checkpoint),
        "expanded_holdings": expanded_holdings,
        "child_collection_job_ids": parse_child_ids(checkpoint),
        "cancel_requested": job.cancel_requested,
        "error_summary": job.error_summary,
        "created_at": timestamp_iso(job.created_at),
        "started_at": timestamp_iso(job.started_at),
        "completed_at": timestamp_iso(job.completed_at),
        "tasks": [fund_task_detail(task)],
    }
