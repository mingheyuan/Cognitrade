"""Tenant filters, parent pagination and task retries in collection summaries."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from research_system.configuration import Settings
from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.instruments import SecurityIdentityResolver
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.market_data.service import MarketDataCenterService
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW

NEXT = AS_OF + timedelta(days=1)


@pytest.fixture
def center(tmp_path: Path) -> Iterator[MarketDataCenterService]:
    db = StrategyDatabase("sqlite://")
    db.create_schema()
    with db.session() as session:
        for timing, (key, parent, owner, symbol) in enumerate(
            (
                ("old", None, "user", "020465"),
                ("new", None, "user", "020464"),
                ("stock", "new", "user", "600519.SH"),
                ("other", "new", "other", "000001.SZ"),
            )
        ):
            session.add(
                MarketDataCollectionJob(
                    id=key,
                    tenant_id="tenant",
                    user_id=owner,
                    idempotency_key=key,
                    job_type=FUND_HOLDING_JOB_TYPE
                    if parent is None
                    else "historical_backfill",
                    start_date=AS_OF,
                    end_date=NEXT,
                    status="partial" if parent is None else "failed",
                    parent_job_id=parent,
                    requested_by=owner,
                    symbols_json=[symbol],
                    created_at=NOW + timedelta(seconds=timing),
                )
            )
            session.flush()
        session.add(
            MarketDataCollectionTask(
                id="task",
                job_id="stock",
                symbol="600519.SH",
                market="CN_EQUITY",
                exchange_timezone="Asia/Shanghai",
                dimension="0_basic",
                start_date=AS_OF,
                end_date=NEXT,
                status="failed",
            )
        )
        session.flush()
        for day, attempt, status in (
            (AS_OF, 1, "failed"),
            (AS_OF, 2, "succeeded"),
            (NEXT, 1, "data_gap"),
        ):
            session.add(
                MarketDataCollectionTaskResult(
                    task_id="task", as_of_date=day, attempt=attempt, status=status
                )
            )
    service = MarketDataCenterService(
        db, Settings.from_env(tmp_path), identity_resolver=SecurityIdentityResolver()
    )
    try:
        yield service
    finally:
        service.close()
        db.close()


@pytest.mark.parametrize(
    ("offset", "ids"), [(0, ["new", "stock"]), (1, ["old"]), (2, [])]
)
def test_fund_pages_count_parents_and_append_only_owned_children(
    center: MarketDataCenterService,
    offset: int,
    ids: list[str],
) -> None:
    page = center.list_collection_jobs(
        tenant_id="tenant",
        user_id="user",
        asset_family="fund",
        status="partial",
        limit=1,
        offset=offset,
    )
    assert page["total_count"] == 2
    assert [x["id"] for x in page["items"]] == ids


def test_equity_summary_counts_only_the_last_attempt_each_day(
    center: MarketDataCenterService,
) -> None:
    page = center.list_collection_jobs(
        tenant_id="tenant",
        user_id="user",
        asset_family="equity",
        symbol=" 600519 ",
        as_of_date=NEXT,
    )
    assert page["total_count"] == 1
    [stock] = page["items"]
    assert stock["tasks"] == []
    assert stock["resolution_summary"] == {
        "total": 2,
        "strict": 1,
        "degraded": 0,
        "skipped": 0,
        "failed": 1,
        "by_status": {"succeeded": 1, "data_gap": 1},
    }
    assert "schema_version" not in stock["progress"]


def test_date_and_tenant_apply_before_symbol_projection(
    center: MarketDataCenterService,
) -> None:
    for tenant, day in (("other", AS_OF), ("tenant", AS_OF - timedelta(days=1))):
        result = center.list_collection_jobs(
            tenant_id=tenant, user_id="user", as_of_date=day, symbol="600519.SH"
        )
        assert result["items"] == []
        assert result["total_count"] == 0
