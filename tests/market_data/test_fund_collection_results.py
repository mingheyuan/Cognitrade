"""Fund result writes obey the paired lease and preserve the last matching child attempt."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from research_system.market_data.fund_collection_jobs import (
    FundChildRun,
    FundExpansionFailure,
)
from research_system.market_data.fund_collection_results import replace_latest_run
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 4, 8, 9, tzinfo=UTC)


def test_only_replace_the_last_record_for_a_child() -> None:
    runs: list[Mapping[str, Any]] = [
        {"job_id": "one", "status": "partial"},
        {"job_id": "two", "status": "succeeded"},
        {"job_id": "one", "status": "queued"},
    ]
    run = FundChildRun(
        job_id="one", status="running", symbols=["600001.SH"], dimensions=["0_basic"], attempt=2
    )
    assert replace_latest_run(runs, run)
    run["status"] = "succeeded"
    assert [item["status"] for item in runs] == ["partial", "succeeded", "running"]


@pytest.mark.parametrize(
    "owner,cancelled,attempt,expected",
    [
        ("replacement", False, 1, "running"),
        ("worker", True, 1, "cancelled"),
        ("worker", False, 1, "failed"),
        ("worker", False, 3, "failed"),
    ],
)
def test_only_owner_can_settle_and_cancellation_precedes_failure(
    owner: str,
    cancelled: bool,
    attempt: int,
    expected: str,
) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    c = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        job_id = c.create_job(
            tenant_id="t",
            user_id="u",
            actor_id="actor",
            fund_code="020464",
            as_of_date=NOW.date(),
            submit=False,
        )["id"]
        with db.session() as session:
            job = session.get_one(MarketDataCollectionJob, job_id)
            task = session.scalars(select(MarketDataCollectionTask)).one()
            job.status = task.status = "running"
            job.cancel_requested = cancelled
            job.lease_owner = task.lease_owner = owner
            job.lease_until = task.lease_until = NOW + timedelta(minutes=2)
            task.attempt_count = attempt
        error = FundExpansionFailure(
            "provider_failure", "unavailable", provider_status="provider_error", retryable=True
        )
        assert c.results.fail_parent(job_id, error, lease_owner="worker") is (owner == "worker")
        with db.session() as session:
            job = session.get_one(MarketDataCollectionJob, job_id)
            task = session.scalars(select(MarketDataCollectionTask)).one()
            assert job.status == task.status == expected
            results = list(session.scalars(select(MarketDataCollectionTaskResult)))
            if expected == "failed":
                assert len(results) == 1
                assert results[0].retryable is (attempt < task.max_attempts)
                assert task.next_retry_at == (
                    (NOW + timedelta(seconds=2)).replace(tzinfo=None) if attempt == 1 else None
                )
            else:
                assert not results
    finally:
        c.close()
        db.close()
