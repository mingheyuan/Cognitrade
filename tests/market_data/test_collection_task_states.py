from collections.abc import Iterator
from datetime import date, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from research_system.market_data.collection import (
    MarketDataCollectionCoordinator,
    collection_result_error,
)
from research_system.market_data.models import (
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.strategies.database import StrategyDatabase


@pytest.fixture
def coordinator() -> Iterator[MarketDataCollectionCoordinator]:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    value = MarketDataCollectionCoordinator(database, collector=Mock(return_value=[]))
    try:
        yield value
    finally:
        value.close()
        database.close()


def collect_two_days(coordinator: MarketDataCollectionCoordinator) -> tuple[date, str]:
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    job = coordinator.create_job(
        tenant_id="tenant",
        user_id="user",
        actor_id="actor",
        symbols=["600519.SH"],
        start_date=today - timedelta(days=1),
        end_date=today,
        dimensions=["0_basic"],
        include_research_archive=False,
        submit=False,
    )
    coordinator.run_job_now(job["id"])
    return today, job["tasks"][0]["id"]


def test_missing_dates_keep_distinct_disclosures(coordinator: MarketDataCollectionCoordinator) -> None:
    today, task_id = collect_two_days(coordinator)
    with coordinator.database.session() as session:
        task = session.get_one(MarketDataCollectionTask, task_id)
        rows = list(
            session.scalars(
                select(MarketDataCollectionTaskResult).order_by(MarketDataCollectionTaskResult.as_of_date)
            )
        )
        assert [r.provider_status for r in rows] == ["missing_result", "missing_result"]
        assert all(r.snapshot_id is not None and r.retryable for r in rows)
        assert rows[0].metrics_json["attempted_reconstruction"] is True
        assert rows[1].metrics_json == {}
        assert task.checkpoint_json["finished_dates"] == [
            (today - timedelta(days=1)).isoformat(),
            today.isoformat(),
        ]
        assert task.status == "failed" and task.retryable and task.next_retry_at is not None
        assert task.last_error_code == "collector_result_missing"
        assert task.last_error_message == "采集结果缺少 0_basic"
        assert task.lease_owner is None and task.lease_until is None


def test_one_provider_failure_keeps_the_other_day(coordinator: MarketDataCollectionCoordinator) -> None:
    coordinator.collector = Mock(side_effect=[[], TimeoutError("private upstream detail")])
    _, task_id = collect_two_days(coordinator)
    with coordinator.database.session() as session:
        task = session.get_one(MarketDataCollectionTask, task_id)
        rows = list(
            session.scalars(
                select(MarketDataCollectionTaskResult).order_by(MarketDataCollectionTaskResult.as_of_date)
            )
        )
        assert [r.provider_status for r in rows] == ["missing_result", "provider_error"]
        assert rows[1].error_code == "TimeoutError"
        assert task.last_error_code == "provider_error"
        assert task.last_error_message and "private upstream detail" not in task.last_error_message
        assert rows[1].error_message and "private upstream detail" not in rows[1].error_message
        assert rows[1].metrics_json["collection_outcome"] == "retryable_failure"


@pytest.mark.parametrize(
    ("status", "reason", "safe", "expected"),
    [
        ("succeeded", None, False, None),
        ("partial", "bounded_archive_gap", True, "historical_partial"),
        ("degraded", "macro_archive_dependency_missing", True, "macro_archive_dependency_missing"),
        ("degraded", "historical_source_current_only", True, "historical_unavailable"),
        ("failed", "provider_error", False, "provider_error"),
        ("data_gap", None, False, "provider_data_gap"),
    ],
)
def test_completion_error_precedence(
    status: str, reason: str | None, safe: bool, expected: str | None
) -> None:
    assert collection_result_error(status, reason, safe) == expected
