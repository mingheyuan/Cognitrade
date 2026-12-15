"""Persist one fund holdings result per task, business date and attempt."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.market_data.models import (
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)


def upsert_fund_result(
    session: Session,
    *,
    task: MarketDataCollectionTask,
    as_of_date: date,
    attempt: int,
    status: str,
    provider_status: str,
    snapshot_id: str | None,
    metrics: dict[str, object],
    error_code: str | None,
    error_message: str | None,
    retryable: bool,
    started_at: datetime | None,
    completed_at: datetime,
) -> None:
    result = session.scalar(
        select(MarketDataCollectionTaskResult).where(
            MarketDataCollectionTaskResult.task_id == task.id,
            MarketDataCollectionTaskResult.as_of_date == as_of_date,
            MarketDataCollectionTaskResult.attempt == attempt,
        )
    )
    if result is None:
        result = MarketDataCollectionTaskResult(
            task_id=task.id,
            as_of_date=as_of_date,
            attempt=attempt,
            status=status,
        )
        session.add(result)
    result.status = status
    result.provider_status = provider_status
    result.snapshot_id = snapshot_id
    result.metrics_json = metrics
    result.error_code = error_code
    result.error_message = error_message
    result.retryable = retryable
    result.started_at = started_at
    result.completed_at = completed_at
