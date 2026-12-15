from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from research_system.market_data.collection import (
    CollectionClaim,
    CollectionJobError,
    CollectionPhase,
    MarketDataCollectionCoordinator,
    await_collection_freeze,
    claim_collection,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.strategies.database import StrategyDatabase


@pytest.fixture
def coordinator() -> Iterator[MarketDataCollectionCoordinator]:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    value = MarketDataCollectionCoordinator(database, collector=Mock(return_value=[]))
    try:
        yield value
    finally:
        value.close()
        database.close()


def queue_job(coordinator: MarketDataCollectionCoordinator) -> str:
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    job = coordinator.create_job(
        tenant_id="tenant",
        user_id="user",
        actor_id="actor",
        symbols=["688041.SH"],
        start_date=today,
        end_date=today,
        dimensions=["3_macro"],
        submit=False,
        include_research_archive=False,
    )
    return str(job["id"])


def test_single_owner_claims_queued_tasks(coordinator: MarketDataCollectionCoordinator) -> None:
    key = queue_job(coordinator)
    first = claim_collection(coordinator.database, key, "owner")
    assert isinstance(first, CollectionClaim)
    assert [spec["dimension"] for spec in first.tasks] == ["3_macro"]
    assert claim_collection(coordinator.database, key, "second") is CollectionPhase.RELEASED
    job = coordinator.get_job(key, tenant_id="tenant", user_id="user")
    assert job["status"] == "running"
    assert job["tasks"][0]["attempt_count"] == 1


def test_pre_cancel_skips_acquisition(coordinator: MarketDataCollectionCoordinator) -> None:
    key = queue_job(coordinator)
    with coordinator.database.session() as session:
        job = session.get_one(MarketDataCollectionJob, key)
        job.cancel_requested = True
    with (
        patch.object(coordinator, "collector") as collect,
        patch.object(coordinator.publication, "confirm_freeze") as freeze,
    ):
        coordinator.run_job_now(key)
    collect.assert_not_called()
    freeze.assert_not_called()
    assert coordinator.get_job(key, tenant_id="tenant", user_id="user")["status"] == "cancelled"


def test_scoped_dependency_does_not_request_full_workflow(
    coordinator: MarketDataCollectionCoordinator,
) -> None:
    key = queue_job(coordinator)
    with patch.object(coordinator, "collector", return_value=[]) as collect:
        coordinator.run_job_now(key)
    assert collect.call_args.kwargs["snapshot_types"] == ["market", "macro"]
    assert collect.call_args.kwargs["uzi_root_route"] is False
    assert collect.call_args.kwargs["no_resume"] is False


def test_failed_settlement_stops_before_archiving(coordinator: MarketDataCollectionCoordinator) -> None:
    key = queue_job(coordinator)
    with (
        patch.object(coordinator.settlement, "checkpoint_sources", return_value=False) as settle,
        patch.object(coordinator.archive, "run_stages") as archive,
        patch.object(coordinator.settlement, "finish_job") as finish,
    ):
        coordinator.run_job_now(key)
    settle.assert_called_once()
    archive.assert_not_called()
    finish.assert_not_called()


def test_lost_lease_cannot_publish_after_archive(coordinator: MarketDataCollectionCoordinator) -> None:
    key = queue_job(coordinator)
    heartbeat = coordinator.leases.lease_heartbeat

    @contextmanager
    def lose_at_exit(
        job_id: str, worker_id: str, *, recovery: bool, lease_deadline: datetime
    ) -> Iterator[object]:
        with heartbeat(job_id, worker_id, recovery=recovery, lease_deadline=lease_deadline) as signals:
            yield signals
            signals.lost.set()

    with (
        patch.object(coordinator.leases, "lease_heartbeat", lose_at_exit),
        patch.object(coordinator.archive, "run_stages") as archive,
        patch.object(coordinator.settlement, "finish_job") as finish,
    ):
        coordinator.run_job_now(key)
    archive.assert_called_once()
    finish.assert_not_called()


def test_manual_proposal_remains_pending(coordinator: MarketDataCollectionCoordinator) -> None:
    with patch.object(coordinator.publication, "confirm_freeze") as confirm:
        assert (
            await_collection_freeze(coordinator, "job", {"proposal_hash": "abc"}, False)
            is CollectionPhase.AWAITING_FREEZE
        )
    confirm.assert_not_called()


def test_auto_freeze_preserves_proposal_binding(coordinator: MarketDataCollectionCoordinator) -> None:
    with patch.object(coordinator.publication, "confirm_freeze") as confirm:
        assert (
            await_collection_freeze(coordinator, "job", {"proposal_hash": "abc"}, True)
            is CollectionPhase.FROZEN
        )
    confirm.assert_called_once_with(
        "job", proposal_hash="abc", acknowledge_degraded=True, published_by="collection_subscription"
    )


def test_blocked_freeze_records_failure_without_undoing_acquisition(
    coordinator: MarketDataCollectionCoordinator,
) -> None:
    failure = CollectionJobError("collection_freeze_proposal_changed", "候选已变更")
    with (
        patch.object(coordinator.publication, "confirm_freeze", side_effect=failure),
        patch("research_system.market_data.collection.record_runtime_failure") as record,
    ):
        assert (
            await_collection_freeze(coordinator, "job", {"proposal_hash": "abc"}, True)
            is CollectionPhase.AWAITING_FREEZE
        )
    record.assert_called_once_with("market.auto_freeze", failure)
