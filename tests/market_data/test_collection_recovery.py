"""Exercise job-scoped recovery under real transaction and lease boundaries."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from threading import Event
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.collection_controls import (
    queue_agent_recovery,
    request_cancellation,
)
from research_system.market_data.collection_recovery import CollectionRecovery
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase


@pytest.fixture
def queued_recovery() -> Iterator[tuple[CollectionRecovery, str]]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    coordinator = MarketDataCollectionCoordinator(database, collector=Mock())
    try:
        job = coordinator.create_job(
            tenant_id="tenant", user_id="user", actor_id="user", symbols=["688041.SH"],
            start_date=date(2025, 4, 11), end_date=date(2025, 4, 11), dimensions="all", submit=False,
        )
        key = job["id"]
        with database.session() as session:
            row = session.get_one(MarketDataCollectionJob, key)
            row.status = "partial"
            queue_agent_recovery(row, "operator", coordinator.registry)
        yield coordinator.recovery, key
    finally:
        coordinator.close()
        database.close()


def test_claim_captures_entire_job_and_honors_durable_cancellation(
    queued_recovery: tuple[CollectionRecovery, str],
) -> None:
    recovery, key = queued_recovery
    started = datetime.now(UTC)
    tasks = recovery.claim(key, "first", started)
    assert tasks and recovery.claim(key, "second", started) is None
    with recovery.database.session() as session:
        expected = session.scalars(select(MarketDataCollectionTask.id).where(MarketDataCollectionTask.job_id == key))
        assert set(tasks) == set(expected)
        assert request_cancellation(session, session.get_one(MarketDataCollectionJob, key))

    with recovery.lock:
        assert not recovery.complete_locked(
            key, "first", Event(), {"attempted": 1}, started_at=started, completed_at=datetime.now(UTC),
        )
    with recovery.database.session() as session:
        checkpoint = session.get_one(MarketDataCollectionJob, key).checkpoint_json
        assert checkpoint["agent_recovery"]["status"] == "cancelled"
        assert checkpoint["agent_recovery"]["lease_owner"] is None
        assert checkpoint["agent_recovery"]["requested_by"] == "operator"
        assert checkpoint["publication"]["error_code"] == "agent_recovery_cancelled"


def test_expired_worker_cannot_commit_a_failure(queued_recovery: tuple[CollectionRecovery, str]) -> None:
    recovery, key = queued_recovery
    assert recovery.claim(key, "expired", datetime.now(UTC) - timedelta(hours=1))
    with recovery.database.session() as session:
        before = session.get_one(MarketDataCollectionJob, key).checkpoint_json
    recovery.record_interruption(key, "missing_inputs", worker_id="expired")
    with recovery.database.session() as session:
        assert session.get_one(MarketDataCollectionJob, key).checkpoint_json == before
