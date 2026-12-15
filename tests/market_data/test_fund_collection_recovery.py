"""A resumed wave reuses completed children from its original time window."""

from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.fund_collection_leases import FundRecoveryLease
from research_system.market_data.fund_collection_recovery import (
    child_completed_in_wave,
    claim_wave,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.persistence.database import StrategyDatabase

NOW = datetime(2025, 4, 9, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "status,seconds,completed",
    [("succeeded", -1, False), ("succeeded", 0, True), ("failed", 1, True), ("running", 1, False)],
)
def test_child_terminal_time_is_inclusive(status: str, seconds: int, completed: bool) -> None:
    value = {"status": status, "completed_at": (NOW + timedelta(seconds=seconds)).isoformat()}
    assert child_completed_in_wave({"agent_recovery": value}, started_at=NOW) is completed


@pytest.mark.parametrize("resumed,expected_attempt", [(True, 2), (False, 3)])
def test_claim_preserves_saved_child_order_and_prevents_a_second_worker(
    resumed: bool,
    expected_attempt: int,
) -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    original = NOW - timedelta(minutes=30)
    children = [{"job_id": "second", "attempted": 3}, {"job_id": "first", "attempted": 1}]
    recovery = {
        "status": "queued",
        "started_at": original.isoformat(),
        "attempt": 2,
        "children": children,
        "resumed_at": NOW.isoformat() if resumed else None,
    }
    try:
        with db.session() as session:
            session.add(
                MarketDataCollectionJob(
                    id="job",
                    tenant_id="t",
                    user_id="u",
                    requested_by="u",
                    idempotency_key="fund",
                    job_type=FUND_HOLDING_JOB_TYPE,
                    status="partial",
                    checkpoint_json={"agent_recovery": recovery},
                    start_date=NOW.date(),
                    end_date=NOW.date(),
                )
            )
        deadline = NOW + timedelta(minutes=3)
        wave = claim_wave(FundRecoveryLease(db, lambda: NOW, "job", "worker", Event(), deadline), NOW)
        assert wave is not None
        assert wave.started_at == NOW
        assert wave.original_start == original
        assert wave.children == children
        assert wave.resumed == resumed
        assert (
            claim_wave(FundRecoveryLease(db, lambda: NOW, "job", "other", Event(), deadline), NOW)
            is None
        )
        with db.session() as session:
            stored = session.get_one(MarketDataCollectionJob, "job").checkpoint_json["agent_recovery"]
            assert stored["attempt"] == expected_attempt
            assert stored["lease_owner"] == "worker"
    finally:
        db.close()
