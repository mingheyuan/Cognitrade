"""The worker can only extend a live fund parent and matching task together."""

from datetime import UTC, datetime, timedelta

import pytest

from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.fund_collection_leases import FundCollectionLeases
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase


@pytest.mark.parametrize(
    "parent_delta,task_delta,task_owner,cancelled,expected",
    [
        (40, 30, "worker", False, "renewed"),
        (40, 30, "worker", True, "cancelled"),
        (0, 30, "worker", False, "lost"),
        (40, -1, "worker", True, "lost"),
        (40, 30, "other", False, "lost"),
    ],
)
def test_renew_both_or_neither(
    parent_delta: int, task_delta: int, task_owner: str, cancelled: bool, expected: str,
) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    now = datetime(2025, 4, 8, 3, tzinfo=UTC)
    parent_until = now + timedelta(seconds=parent_delta)
    task_until = now + timedelta(seconds=task_delta)
    leases = FundCollectionLeases(db, lambda: now)
    try:
        with db.session() as session:
            session.add(MarketDataCollectionJob(
                id="parent", tenant_id="t", user_id="u", requested_by="u", idempotency_key="fund",
                job_type=FUND_HOLDING_JOB_TYPE, status="running", lease_owner="worker", lease_until=parent_until,
                start_date=now.date(), end_date=now.date(), cancel_requested=cancelled,
            ))
            session.flush()
            session.add(MarketDataCollectionTask(
                job_id="parent", id="task", symbol="020464", dimension="fund_top_holdings",
                market="CN_FUND", exchange_timezone="Asia/Shanghai", start_date=now.date(), end_date=now.date(),
                status="running", lease_owner=task_owner, lease_until=task_until,
            ))
        assert leases.inspect_lease("parent", "task", "worker") == ("active" if expected == "renewed" else expected)
        assert leases.renew_lease("parent", "task", "worker") == expected
        if expected == "renewed":
            parent_until = task_until = now + timedelta(minutes=3)
        with db.session() as session:
            parent = session.get_one(MarketDataCollectionJob, "parent")
            task = session.get_one(MarketDataCollectionTask, "task")
            assert parent.lease_until == parent_until.replace(tzinfo=None)
            assert task.lease_until == task_until.replace(tzinfo=None)
    finally:
        db.close()
