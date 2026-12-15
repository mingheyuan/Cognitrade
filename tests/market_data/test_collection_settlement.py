"""Settle one attempt without replacing results from already committed days."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from research_system.market_data.collection_leases import CollectionLeases
from research_system.market_data.collection_settlement import CollectionSettlement
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.persistence.database import StrategyDatabase


@pytest.mark.parametrize("attempt,wait", [(1, 2), (2, 4), (3, None)])
def test_failure_preserves_completed_day_and_applies_attempt_limit(attempt: int, wait: int | None) -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    settlement = CollectionSettlement(database, CollectionLeases(database), Mock(), Mock())
    start, end = date(2025, 4, 9), date(2025, 4, 10)
    expires = datetime.now(UTC) + timedelta(minutes=3)
    try:
        with database.session() as session:
            session.add(MarketDataCollectionJob(
                id="job", tenant_id="tenant", user_id="user", requested_by="user", idempotency_key="key",
                start_date=start, end_date=end, status="running", lease_owner="worker", lease_until=expires,
            ))
            session.flush()
            session.add(MarketDataCollectionTask(
                id="task", job_id="job", symbol="600519.SH", market="CN_EQUITY", exchange_timezone="Asia/Shanghai",
                dimension="0_basic", start_date=start, end_date=end, status="running",
                attempt_count=attempt, max_attempts=3, lease_owner="worker", lease_until=expires,
            ))
            session.flush()
            session.add(MarketDataCollectionTaskResult(
                id="kept", task_id="task", as_of_date=start, attempt=attempt, status="succeeded",
            ))
        settlement.fail_task(
            "task", TimeoutError("private detail"), stage="task", job_id="job", worker_id="worker",
        )
        with database.session() as session:
            task = session.get_one(MarketDataCollectionTask, "task")
            kept, failed = session.scalars(
                select(MarketDataCollectionTaskResult).order_by(MarketDataCollectionTaskResult.as_of_date)
            )
            assert kept.id == "kept" and kept.status == "succeeded"
            assert failed.as_of_date == end and failed.status == "failed"
            assert failed.error_message == "task failed with TimeoutError"
            assert task.checkpoint_json == {"attempt": attempt, "finished_dates": [start.isoformat(), end.isoformat()]}
            assert task.lease_owner is None and task.lease_until is None
            if wait is None:
                assert task.next_retry_at is None
            else:
                assert task.next_retry_at == task.updated_at + timedelta(seconds=wait)
    finally:
        database.close()
