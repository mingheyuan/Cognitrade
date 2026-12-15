"""Check when the service can submit a group of daily fund jobs."""

from collections.abc import Iterator
from datetime import date
from unittest.mock import Mock, call

import pytest

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.service_collection import FundCollectionRequest
from research_system.persistence.database import StrategyDatabase

MONDAY = date(2026, 8, 17)
TUESDAY = date(2026, 8, 18)


@pytest.fixture
def storage() -> Iterator[StrategyDatabase]:
    db = StrategyDatabase("sqlite://")
    db.create_schema()
    try:
        yield db
    finally:
        db.close()


def request_days() -> FundCollectionRequest:
    return FundCollectionRequest(
        tenant_id="tenant",
        user_id="owner",
        actor_id="actor",
        fund_code="020464",
        start_date=MONDAY,
        end_date=TUESDAY,
        mode="missing_or_stale",
        max_concurrency=3,
    )


def test_later_creation_failure_does_not_submit_earlier_days(
    storage: StrategyDatabase,
) -> None:
    coordinator = Mock(spec=FundHoldingCollectionCoordinator)
    coordinator._local_today.return_value = TUESDAY
    failure = CollectionJobError("conflict", "overlapping day", status_code=409)
    coordinator.create_job.side_effect = [{"job_id": "monday"}, failure]
    with pytest.raises(CollectionJobError) as exc:
        request_days().schedule(storage, coordinator)
    assert exc.value is failure
    assert [c.kwargs["as_of_date"] for c in coordinator.create_job.call_args_list] == [
        MONDAY,
        TUESDAY,
    ]
    assert all(
        c.kwargs["submit"] is False for c in coordinator.create_job.call_args_list
    )
    coordinator.submit.assert_not_called()


def test_submit_all_after_creation_accepts_legacy_id(storage: StrategyDatabase) -> None:
    coordinator = Mock(spec=FundHoldingCollectionCoordinator)
    coordinator._local_today.return_value = TUESDAY
    coordinator.create_job.side_effect = [{"id": "monday"}, {"job_id": "tuesday"}]
    batch = request_days()
    payload = batch.schedule(storage, coordinator)
    assert coordinator.method_calls == [
        call._local_today(),
        call.create_job(**batch.job_args(MONDAY), submit=False),
        call.create_job(**batch.job_args(TUESDAY), submit=False),
        call.submit("monday"),
        call.submit("tuesday"),
    ]
    assert payload["id"] == "monday"
    assert payload["trading_dates"] == ["2026-08-17", "2026-08-18"]
    assert payload["reused_jobs"] == []


def test_creation_only_proxy_never_receives_submit_option(
    storage: StrategyDatabase,
) -> None:
    proxy = Mock(spec=["_local_today", "create_job"])
    proxy._local_today.return_value = TUESDAY
    proxy.create_job.side_effect = [{"id": "first"}, {"id": "second"}]
    batch = request_days()
    payload = batch.schedule(storage, proxy)
    assert proxy.create_job.call_args_list == [
        call(**batch.job_args(d)) for d in (MONDAY, TUESDAY)
    ]
    assert payload["created_jobs"] == [{"id": "first"}, {"id": "second"}]
