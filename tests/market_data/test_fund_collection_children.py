"""Parent recovery must leave actively owned stock collections alone."""

from datetime import UTC, datetime, timedelta

import pytest

from research_system.market_data.fund_collection_children import child_action
from research_system.market_data.fund_collection_jobs import FundClaim
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 5, 6, 5, tzinfo=UTC)


def stock_job(job_id: str, status: str, seconds: int) -> MarketDataCollectionJob:
    return MarketDataCollectionJob(
        id=job_id,
        tenant_id="t",
        user_id="u",
        requested_by="u",
        idempotency_key=job_id,
        job_type="current_refresh",
        status=status,
        start_date=NOW.date(),
        end_date=NOW.date(),
        symbols_json=["600001.SH"],
        dimensions_json=["0_basic"],
        lease_owner="another",
        lease_until=NOW + timedelta(seconds=seconds),
    )


@pytest.mark.parametrize(
    "status,job_delta,task_delta,expected",
    [
        ("running", 0, 1, "wait"),
        ("running", 1, 0, "wait"),
        ("running", 0, 0, "run"),
        ("succeeded", 0, 0, "finished"),
    ],
)
def test_reclaim_only_when_every_lease_expires(
    status: str,
    job_delta: int,
    task_delta: int,
    expected: str,
) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        with db.session() as session:
            session.add(stock_job("child", status, job_delta))
            session.flush()
            session.add(
                MarketDataCollectionTask(
                    id="task",
                    job_id="child",
                    status=status,
                    market="CN_EQUITY",
                    symbol="600001.SH",
                    dimension="0_basic",
                    exchange_timezone="Asia/Shanghai",
                    start_date=NOW.date(),
                    end_date=NOW.date(),
                    lease_owner="another",
                    lease_until=NOW + timedelta(seconds=task_delta),
                )
            )
        with db.session() as session:
            assert child_action(session, "child", lambda: NOW) == expected
        with db.session() as session:
            child = session.get_one(MarketDataCollectionJob, "child")
            task = session.get_one(MarketDataCollectionTask, "task")
            assert child.status == task.status == ("queued" if expected == "run" else status)
            assert child.lease_owner == task.lease_owner == (None if expected == "run" else "another")
    finally:
        db.close()


def test_restart_finds_linked_job_without_checkpoint_but_excludes_other_user() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        parent = coordinator.create_job(
            tenant_id="t",
            user_id="u",
            actor_id="actor",
            fund_code="020464",
            as_of_date=NOW.date(),
            submit=False,
        )
        job_id = parent["id"]
        task_id = parent["tasks"][0]["id"]
        deadline = NOW + timedelta(minutes=1)
        with db.session() as session:
            job = session.get_one(MarketDataCollectionJob, job_id)
            task = session.get_one(MarketDataCollectionTask, task_id)
            job.status = task.status = "running"
            job.lease_owner = task.lease_owner = "fund"
            job.lease_until = task.lease_until = deadline
            for user in ("u", "other"):
                child = stock_job(user, "queued", 0)
                child.parent_job_id = job_id
                child.user_id = user
                session.add(child)
        claim = FundClaim(
            job_id=job_id,
            task_id=task_id,
            lease_owner="fund",
            lease_until=deadline,
            tenant_id="t",
            user_id="u",
            actor_id="actor",
            origin="manual",
            subscription_id=None,
            fund_code="020464",
            as_of_date=NOW.date(),
            mode="missing_or_stale",
            max_concurrency=1,
            publish_when_complete=False,
            investment_cycle="long_term",
            equity_dimensions=list(coordinator.equity_collection.registry.dimension_ids),
            retry_scope_by_symbol={},
            attempt=1,
            checkpoint={},
        )
        pending = coordinator.children.select_pending(claim)
        assert [row["job_id"] for row in pending] == ["u"]
        with db.session() as session:
            assert session.get_one(MarketDataCollectionJob, job_id).checkpoint_json["child_job_ids"] == [
                "u"
            ]
    finally:
        coordinator.close()
        db.close()
