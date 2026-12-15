from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
    CollectionStage,
)
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.strategies.database import StrategyDatabase


@pytest.mark.parametrize("fund", [True, False])
def test_create_replay_and_cancel_keep_version_private(fund: bool) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    day = date(2026, 8, 3)
    coordinator = FundHoldingCollectionCoordinator(db) if fund else MarketDataCollectionCoordinator(db)
    try:
        def create() -> dict[str, Any]:
            if isinstance(coordinator, FundHoldingCollectionCoordinator):
                return coordinator.create_job(
                    fund_code="020464", as_of_date=day, submit=False, idempotency_key="write",
                    tenant_id="tenant", user_id="user", actor_id="actor",
                )
            return coordinator.create_job(
                symbols=["600519.SH"], start_date=day, end_date=day, dimensions=["0_basic"], submit=False,
                idempotency_key="write", tenant_id="tenant", user_id="user", actor_id="actor",
            )

        first = create()
        assert first["id"] == create()["id"]
        with db.session() as session:
            row = session.get(MarketDataCollectionJob, first["id"])
            assert row is not None
            assert row.request_json["schema_version"] == row.progress_json["schema_version"] == "1"
            assert CollectionJobProgress.from_db(row.progress_json).public_payload() == first["progress"]
            assert "schema_version" not in first["progress"]
            # Idempotency must span jobs created before and after versioned writes.
            row.request_json = CollectionJobRequest.from_db(row.request_json).public_payload()
            row.progress_json = first["progress"]
        assert create()["id"] == first["id"]
        cancelled = coordinator.cancel(first["id"], tenant_id="tenant", user_id="user", actor_id="actor")
        if isinstance(coordinator, FundHoldingCollectionCoordinator):
            # A queued parent records the request first. Recovery then settles cancellation.
            assert "schema_version" not in cancelled["progress"]
            assert coordinator.resume_pending() == []
            cancelled = coordinator.get_job(first["id"], tenant_id="tenant", user_id="user")
        with db.session() as session:
            row = session.get(MarketDataCollectionJob, first["id"])
            assert row is not None and row.progress_json["schema_version"] == "1"
            assert CollectionJobProgress.from_db(row.progress_json).public_payload() == cancelled["progress"]
            assert "schema_version" not in cancelled["progress"]
    finally:
        coordinator.close()
        db.close()


@pytest.mark.parametrize("stage", [
    "research_archive", "native_postfetch", "research_enrichment",
    "company_profile_dependency_rebuild", "native_quant_auxiliary",
])
def test_stage_writes_preserve_provider_and_other_worker_fields(stage: CollectionStage) -> None:
    prior = {"provider": {"phase": "persisting"}, "other_worker_progress": 1}
    progress = CollectionJobProgress.from_db(prior)
    progress.record_stage(stage, {"status": "partial", "failed": 1})
    saved = progress.to_db()
    assert saved == {"schema_version": "1", **prior, stage: {"status": "partial", "failed": 1}}
    assert CollectionJobProgress.from_db(saved).public_payload() == {
        **prior, stage: {"status": "partial", "failed": 1},
    }
