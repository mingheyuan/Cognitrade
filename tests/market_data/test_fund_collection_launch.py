"""One parent per subscription window, with all equity dimensions preserved."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.fund_collection_jobs import (
    parse_fund_day,
    parse_fund_symbol,
)
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSubscription,
)
from research_system.persistence.database import StrategyDatabase


def test_fund_scope_rejects_conflicting_codes_and_multiday_ranges() -> None:
    assert parse_fund_symbol(fund_code="OF020464", symbols=["020464.OF"]) == "020464"
    with pytest.raises(CollectionJobError) as code:
        parse_fund_symbol(fund_code="020464", symbols=["020465"])
    assert code.value.code == "fund_collection_symbol_conflict"
    day = datetime(2025, 4, 7, tzinfo=UTC).date()
    with pytest.raises(CollectionJobError) as days:
        parse_fund_day(as_of_date=None, start_date=day, end_date=day + timedelta(days=1))
    assert days.value.code == "fund_collection_date_range_invalid"


def test_subscription_launch_and_replay_share_one_holdings_task() -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    now = datetime(2025, 4, 7, 16, 5, tzinfo=UTC)
    due = now - timedelta(minutes=1)
    coordinator = FundHoldingCollectionCoordinator(database, clock=lambda: now)
    local = timezone(timedelta(hours=8))
    try:
        with database.session() as session:
            session.add(MarketDataSubscription(
                id="subscription", tenant_id="t", user_id="u", symbol="020464", market="CN_FUND",
                exchange_timezone="Asia/Shanghai", enabled=True, next_run_at=due, last_status="authorized",
            ))

        def create(key: str) -> str:
            reply = coordinator.create_job(
                tenant_id="t", user_id="u", actor_id="scheduler", idempotency_key=key,
                origin="subscription", subscription_id=" subscription ",
                subscription_claim_until=due.astimezone(local), fund_code="020464.OF",
                as_of_date=now.astimezone(local).date(), submit=False,
            )
            return str(reply["id"])

        first = create("same")
        assert create("same") == first
        with pytest.raises(CollectionJobError) as lost:
            create("second")
        assert lost.value.code == "collection_subscription_claim_lost"
        with database.session() as session:
            subscription = session.get_one(MarketDataSubscription, "subscription")
            assert subscription.last_status == "launching"
            assert subscription.updated_at == now.replace(tzinfo=None)
            job = session.scalars(select(MarketDataCollectionJob)).one()
            task = session.scalars(select(MarketDataCollectionTask)).one()
            assert job.id == task.job_id == first
            assert task.start_date == task.end_date == now.astimezone(local).date()
            assert (task.symbol, task.market, task.dimension) == ("020464", "CN_FUND", "fund_top_holdings")
            assert job.request_json["equity_dimensions"] == list(coordinator.equity_collection.registry.dimension_ids)
            assert job.progress_json["total"] == 1
    finally:
        coordinator.close()
        database.close()
