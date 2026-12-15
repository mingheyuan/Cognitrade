"""Read a single fund parent's progress and its owned children without altering storage."""

from datetime import UTC, datetime, timedelta
from threading import RLock

import pytest
from pydantic import ValidationError

from research_system.market_data.fund_collection_queries import linked_stock_evidence
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 4, 8, 2, 5, tzinfo=UTC)


def launch(coordinator: FundHoldingCollectionCoordinator) -> tuple[str, str]:
    parent = coordinator.create_job(
        tenant_id="t",
        user_id="u",
        actor_id="user",
        fund_code="020464",
        as_of_date=NOW.date(),
        submit=False,
    )
    assert "schema_version" not in parent["progress"]
    return parent["id"], parent["tasks"][0]["id"]


def test_lease_and_attempt_only_advance_once_and_project_the_same_status() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        job_id, task_id = launch(coordinator)
        lock = RLock()
        claim = coordinator.leases.claim_parent(
            job_id, lock, coordinator.equity_collection
        )
        assert claim is not None
        assert claim["task_id"] == task_id
        assert claim["lease_until"] == NOW + timedelta(minutes=3)
        assert (
            coordinator.leases.claim_parent(job_id, lock, coordinator.equity_collection)
            is None
        )
        detail = coordinator.get_job(job_id, tenant_id="t", user_id="u")
        assert detail["status"] == detail["tasks"][0]["status"] == "running"
        assert detail["tasks"][0]["attempt_count"] == claim["attempt"] == 1
        assert detail["started_at"] == NOW.isoformat()
        with db.session() as session:
            parent = session.get_one(MarketDataCollectionJob, job_id)
            task = session.get_one(MarketDataCollectionTask, task_id)
            assert parent.lease_owner == task.lease_owner == claim["lease_owner"]
            assert (
                parent.lease_until
                == task.lease_until
                == claim["lease_until"].replace(tzinfo=None)
            )
            assert parent.progress_json["schema_version"] == "1"
            assert "schema_version" not in detail["progress"]
    finally:
        coordinator.close()
        db.close()


def test_invalid_stored_request_rolls_back_both_leases() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        job_id, task_id = launch(coordinator)
        with db.session() as session:
            parent = session.get_one(MarketDataCollectionJob, job_id)
            parent.request_json = {"equity_dimensions": 42}
        with pytest.raises(ValidationError):
            coordinator.leases.claim_parent(
                job_id, RLock(), coordinator.equity_collection
            )
        with db.session() as session:
            parent = session.get_one(MarketDataCollectionJob, job_id)
            task = session.get_one(MarketDataCollectionTask, task_id)
            assert parent.lease_owner is task.lease_owner is None
            assert parent.lease_until is task.lease_until is None
            assert parent.status == task.status == "queued"
            assert task.attempt_count == 0
    finally:
        coordinator.close()
        db.close()


def test_detail_only_reads_task_results_for_the_same_owner() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        job_id, _ = launch(coordinator)
        with db.session() as session:
            for tenant, user in (("t", "u"), ("t", "v"), ("other", "u")):
                key = f"{tenant}-{user}"
                session.add(
                    MarketDataCollectionJob(
                        id=key,
                        tenant_id=tenant,
                        user_id=user,
                        parent_job_id=job_id,
                        requested_by=user,
                        idempotency_key=key,
                        start_date=NOW.date(),
                        end_date=NOW.date(),
                    )
                )
                session.flush()
                session.add(
                    MarketDataCollectionTask(
                        id=key,
                        job_id=key,
                        market="CN_EQUITY",
                        symbol="600001.SH",
                        dimension="0_basic",
                        exchange_timezone="Asia/Shanghai",
                        start_date=NOW.date(),
                        end_date=NOW.date(),
                    )
                )
                session.flush()
                session.add(
                    MarketDataCollectionTaskResult(
                        id=key,
                        task_id=key,
                        as_of_date=NOW.date(),
                        attempt=1,
                        status="available",
                    )
                )
        with db.session() as session:
            parent = session.get_one(MarketDataCollectionJob, job_id)
            tasks, results = linked_stock_evidence(session, parent)
            assert [task.job_id for task in tasks] == ["t-u"]
            assert [row.task_id for row in results] == ["t-u"]
    finally:
        coordinator.close()
        db.close()
