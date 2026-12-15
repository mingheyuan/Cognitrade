"""Exercise the subscription claim and launch transaction without starting a worker."""

from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from research_system.market_data.collection import (
    CollectionJobError,
    MarketDataCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSubscription,
)
from research_system.persistence.database import StrategyDatabase


@pytest.mark.parametrize("key", ["subscription-1", " subscription-1 "])
def test_launch_uses_exact_scheduler_claim_before_normalizing_stored_id(key: str) -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    coordinator = MarketDataCollectionCoordinator(database)
    day = date(2025, 5, 6)
    scheduled = datetime(2025, 5, 6, 8, tzinfo=UTC)
    try:
        with database.session() as session:
            session.add(MarketDataSubscription(
                id=key, tenant_id="tenant", user_id="owner", enabled=True, symbol="600519.SH",
                market="CN_EQUITY", exchange_timezone="Asia/Shanghai", next_run_at=scheduled,
                last_status="authorized",
            ))

        def launch(claim: datetime) -> str:
            result = coordinator.create_job(
                tenant_id="tenant", user_id="owner", actor_id="scheduler", origin="subscription",
                subscription_id=key, subscription_claim_until=claim, idempotency_key="launch",
                start_date=day, end_date=day, symbols=["600519.sh", "600519.SH"],
                dimensions=["0_basic", "2_kline", "0_basic"],
            )
            return str(result["id"])

        with patch.object(coordinator, "submit") as submit:
            with pytest.raises(CollectionJobError) as stale:
                launch(scheduled + timedelta(seconds=1))
            assert stale.value.code == "collection_subscription_claim_lost"
            with database.session() as session:
                assert session.scalar(select(MarketDataCollectionJob)) is None
                assert session.scalar(select(MarketDataCollectionTask)) is None
                assert session.scalar(select(MarketDataSubscription.last_status)) == "authorized"
            job_id = launch(scheduled.astimezone(timezone(timedelta(hours=8))))
            assert launch(scheduled) == job_id
            submit.assert_called_once_with(job_id)

        with database.session() as session:
            job = session.get(MarketDataCollectionJob, job_id)
            assert job is not None
            assert job.subscription_id == job.request_json["subscription_id"] == "subscription-1"
            assert job.progress_json["total"] == 2
            assert session.scalar(select(MarketDataSubscription.last_status)) == "launching"
            tasks = session.scalars(select(MarketDataCollectionTask).order_by(MarketDataCollectionTask.dimension))
            assert [(row.symbol, row.dimension) for row in tasks] == [("600519.SH", "0_basic"), ("600519.SH", "2_kline")]
    finally:
        coordinator.close()
        database.close()
