"""Portable job locks, ownership fences and progress settlement in SQLite."""

from datetime import date

import pytest

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.collection_store import (
    CollectionStore,
    lock_equity_job,
    owned_job,
    set_job_progress,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase


@pytest.mark.parametrize("lock", [True, False])
def test_job_read_is_scoped_to_tenant_owner_and_equity_family(lock: bool) -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    day = date(2025, 9, 12)
    try:
        with database.session() as session:
            for key, kind in [("equity", "historical_backfill"), ("fund", "fund_holding_expansion")]:
                session.add(MarketDataCollectionJob(
                    id=key, idempotency_key=key, tenant_id="tenant", user_id="user", requested_by="worker",
                    start_date=day, end_date=day, max_concurrency=2, job_type=kind,
                ))
        assert CollectionStore(database).job_concurrency("equity") == 2
        with database.session() as session:
            assert lock_equity_job(session, "fund") is None
            job = owned_job(session, "equity", tenant_id="tenant", user_id="user", lock=lock)
            assert job.id == "equity"
            for key, tenant, user in [
                ("fund", "tenant", "user"), ("equity", "other", "user"),
                ("equity", "tenant", "other"), ("removed", "tenant", "user"),
            ]:
                with pytest.raises(CollectionJobError) as error:
                    owned_job(session, key, tenant_id=tenant, user_id=user, lock=lock)
                assert error.value.code == "collection_job_not_found"
                assert error.value.status_code == 404
    finally:
        database.close()


def test_settlement_preserves_checkpoint_and_stage_progress_in_task_order() -> None:
    job = MarketDataCollectionJob(
        progress_json={"provider": {"phase": "persisting"}, "research_archive": {"status": "partial"}},
        checkpoint_json={"agent_recovery": {"status": "queued"}},
    )
    tasks = [MarketDataCollectionTask(id=key, status=status) for key, status in (
        ("b", "succeeded"), ("a", "running"), ("c", "failed"),
    )]
    archive = set_job_progress(job, tasks)
    assert archive is not None and archive.status == "partial"
    assert job.progress_json["completed"] == 2
    assert job.progress_json["total"] == 3
    assert job.progress_json["provider"]["phase"] == "persisting"
    assert job.checkpoint_json == {"agent_recovery": {"status": "queued"}, "finished_task_ids": ["b", "c"]}
