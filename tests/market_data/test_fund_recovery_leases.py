"""A reclaimed fund recovery lease cannot make any later durable transition."""

from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import patch

import pytest

from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.fund_collection_leases import FundRecoveryLease
from research_system.market_data.models import MarketDataCollectionJob
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 5, 9, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "owner,delta",
    [("new-owner", 45), ("old-owner", 0), ("old-owner", -1)],
)
def test_old_worker_cannot_overwrite_reclaimed_or_expired_progress(owner: str, delta: int) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    recovery = {
        "status": "running",
        "lease_owner": owner,
        "lease_until": (NOW + timedelta(seconds=delta)).isoformat(),
        "attempted": 7,
    }
    checkpoint = {"agent_recovery": recovery, "publication_candidate": {"proposal_hash": "new"}}
    try:
        with db.session() as session:
            session.add(
                MarketDataCollectionJob(
                    id="job",
                    tenant_id="t",
                    user_id="u",
                    requested_by="u",
                    idempotency_key="key",
                    job_type=FUND_HOLDING_JOB_TYPE,
                    status="partial",
                    checkpoint_json=checkpoint,
                    start_date=NOW.date(),
                    end_date=NOW.date(),
                )
            )
        lease = FundRecoveryLease(
            db,
            lambda: NOW,
            "job",
            "old-owner",
            Event(),
            NOW + timedelta(minutes=2),
        )
        assert not lease.persist_children([{"job_id": "child", "attempted": 1}])
        assert lease.cancellation.is_set()
        lease.cancel()
        with db.session() as session:
            assert session.get_one(MarketDataCollectionJob, "job").checkpoint_json == checkpoint
    finally:
        db.close()


@pytest.mark.parametrize("delta,active", [(1, True), (0, False)])
def test_storage_error_never_extends_the_known_deadline(delta: int, active: bool) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    try:
        deadline = NOW + timedelta(seconds=delta)
        lease = FundRecoveryLease(db, lambda: NOW, "job", "owner", Event(), deadline)
        with patch.object(lease, "renew", side_effect=OSError("storage unavailable")) as renewal:
            assert lease.maintain() is active
        renewal.assert_called_once_with()
        assert lease.cancellation.is_set() is not active
        assert lease.until == deadline
    finally:
        db.close()
