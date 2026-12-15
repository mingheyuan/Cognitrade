"""Control decisions share a parent lock without conflating terminal and childless work."""

from datetime import UTC, datetime

import pytest

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.fund_collection_controls import (
    enqueue_recovery,
    validate_retry,
)
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 4, 8, 6, tzinfo=UTC)


@pytest.mark.parametrize(
    "state,cancelled",
    [("queued", True), ("running", True), ("succeeded", False), ("cancelled", False)],
)
def test_cancelling_parent_without_children(state: str, cancelled: bool) -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    coordinator = FundHoldingCollectionCoordinator(database, clock=lambda: NOW)
    try:
        created = coordinator.create_job(
            tenant_id="t",
            user_id="u",
            actor_id="actor",
            fund_code="020464",
            as_of_date=NOW.date(),
            submit=False,
        )
        job_id = created["id"]
        with database.session() as session:
            job = session.get_one(MarketDataCollectionJob, job_id)
            job.status = state
        detail = coordinator.cancel(job_id, tenant_id="t", user_id="u", actor_id="actor")
        assert detail["cancel_requested"] is cancelled
        if cancelled:
            assert coordinator._cancellations[job_id].is_set()
        else:
            assert job_id not in coordinator._cancellations
    finally:
        coordinator.close()
        database.close()


def test_recovery_invalidates_proposal_once_and_blocks_provider_retry() -> None:
    job = MarketDataCollectionJob(
        status="partial",
        checkpoint_json={
            "publication_candidate": {"proposal_hash": "pending"},
            "child_job_ids": ["first", "second"],
        },
    )
    assert enqueue_recovery(job, "initial", lambda: NOW) == ["first", "second"]
    assert "publication_candidate" not in job.checkpoint_json
    assert job.checkpoint_json["publication"]["error_code"] == "agent_recovery_pending"
    assert enqueue_recovery(job, "later", lambda: NOW) == ["first", "second"]
    assert job.checkpoint_json["agent_recovery"]["requested_by"] == "initial"
    with pytest.raises(CollectionJobError) as error:
        validate_retry(job, job.checkpoint_json)
    assert error.value.code == "collection_retry_recovery_running"
