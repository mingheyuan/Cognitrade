"""Recovery owns root equity jobs, with explicit opt-in for parented Agent work."""

from datetime import UTC, datetime, timedelta

import pytest

from research_system.market_data.collection_resume import (
    prepare_agent_resume,
    prepare_resume,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase


@pytest.mark.parametrize("cancelled", [False, True])
def test_resume_preserves_live_lease_and_does_not_claim_fund_children(cancelled: bool) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    now = datetime(2025, 3, 10, 8, tzinfo=UTC)
    try:
        with db.session() as session:
            for key, kind, parent, delta in [
                ("fund", "fund_holding_expansion", None, -1),
                ("child", "historical_backfill", "fund", -1),
                ("active", "historical_backfill", None, 1),
                ("expired", "historical_backfill", None, -1),
            ]:
                session.add(MarketDataCollectionJob(
                    id=key, idempotency_key=key, job_type=kind, parent_job_id=parent, tenant_id="t",
                    user_id="u", requested_by="actor", start_date=now.date(), end_date=now.date(),
                    status="running", lease_owner="worker", lease_until=now + timedelta(seconds=delta),
                    cancel_requested=cancelled and key == "expired",
                ))
                session.flush()
                session.add(MarketDataCollectionTask(
                    id=key, job_id=key, symbol="600519.SH", market="CN_EQUITY",
                    exchange_timezone="Asia/Shanghai", start_date=now.date(), end_date=now.date(),
                    dimension="0_basic", status="running", lease_owner="worker",
                ))
        with db.session() as session:
            ready, recovery = prepare_resume(session, now=now, resume_subscription_jobs=True)
            assert ready == ([] if cancelled else ["expired"])
            assert recovery == []
        with db.session() as session:
            for key in ("active", "child", "fund"):
                assert session.get_one(MarketDataCollectionJob, key).lease_owner == "worker"
                assert session.get_one(MarketDataCollectionTask, key).lease_owner == "worker"
            job = session.get_one(MarketDataCollectionJob, "expired")
            task = session.get_one(MarketDataCollectionTask, "expired")
            assert job.lease_owner is None and task.lease_owner is None
            assert job.status == task.status == ("cancelled" if cancelled else "queued")
    finally:
        db.close()


def test_explicit_agent_resume_discloses_cancellation_and_keeps_published_checkpoint() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    now = datetime(2025, 3, 10, 8, tzinfo=UTC)
    try:
        with db.session() as session:
            for key, status, publication in [
                ("published", "queued", "published"),
                ("cancel", "cancelling", "pending_confirmation"),
                ("pending", "queued", "pending_confirmation"),
            ]:
                session.add(MarketDataCollectionJob(
                    id=key, idempotency_key=key, tenant_id="t", user_id="u", requested_by="actor",
                    start_date=now.date(), end_date=now.date(), status="partial",
                    checkpoint_json={"agent_recovery": {"status": status}, "publication": {"status": publication},
                                     "publication_candidate": {"proposal_hash": key}},
                ))
        with db.session() as session:
            assert prepare_agent_resume(session, ["published", "cancel", "pending"], now=now) == ["pending"]
            cancelled = session.get_one(MarketDataCollectionJob, "cancel").checkpoint_json
            assert "publication_candidate" not in cancelled
            assert cancelled["agent_recovery"]["status"] == "cancelled"
            assert cancelled["publication"]["error_code"] == "agent_recovery_cancelled"
            published = session.get_one(MarketDataCollectionJob, "published").checkpoint_json
            assert published["publication"]["status"] == "published"
            assert "resumed_at" not in published["agent_recovery"]
    finally:
        db.close()
