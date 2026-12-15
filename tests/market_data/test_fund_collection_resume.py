"""A restart can resume a recovery wave only after its durable lease ends."""

from datetime import UTC, datetime, timedelta

import pytest

from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.fund_collection_resume import (
    FundResumePlan,
    select_recovery,
)
from research_system.market_data.models import MarketDataCollectionJob

NOW = datetime(2025, 4, 8, 9, tzinfo=UTC)


def recovery_job(
    status: str, deadline: str, publication: str, children: list[str]
) -> MarketDataCollectionJob:
    return MarketDataCollectionJob(
        id="parent",
        tenant_id="tenant",
        user_id="user",
        requested_by="actor",
        job_type=FUND_HOLDING_JOB_TYPE,
        status="partial",
        updated_at=NOW - timedelta(hours=1),
        checkpoint_json={
            "publication": {"status": publication},
            "agent_recovery": {"status": status, "lease_owner": "another", "lease_until": deadline},
            "child_job_ids": children,
        },
    )


@pytest.mark.parametrize(
    "deadline,publication,queued",
    [
        ("2025-04-08T17:00:01+08:00", "pending_confirmation", False),
        ("2025-04-08T09:00:00Z", "pending_confirmation", True),
        ("bad-date", "pending_confirmation", True),
        ("2025-04-08T08:59:59Z", "published", False),
    ],
)
def test_rolling_restart_does_not_repeat_live_or_published_work(
    deadline: str,
    publication: str,
    queued: bool,
) -> None:
    job = recovery_job("running", deadline, publication, ["one", "two"])
    plan = FundResumePlan()
    select_recovery(job, plan, NOW)
    assert [item["job_id"] for item in plan.recoveries] == (["parent"] if queued else [])
    assert plan.child_ids == (["one", "two"] if queued else [])
    recovery = job.checkpoint_json["agent_recovery"]
    assert recovery["status"] == ("queued" if queued else "running")
    assert recovery["lease_owner"] == (None if queued else "another")


def test_missing_durable_child_reference_fails_without_starting_a_worker() -> None:
    job = recovery_job("running", "2025-04-08T08:59:59Z", "pending_confirmation", [])
    updated_at = job.updated_at
    plan = FundResumePlan()
    select_recovery(job, plan, NOW)
    assert plan == FundResumePlan()
    assert job.updated_at == updated_at
    recovery = job.checkpoint_json["agent_recovery"]
    assert recovery["status"] == "failed"
    assert recovery["error_code"] == "agent_recovery_children_missing"
    assert recovery["lease_owner"] == "another"


def test_cancellation_precedes_publication_check_and_keeps_child_order() -> None:
    job = recovery_job("cancelling", "2025-04-08T09:01:00Z", "published", ["b", "a"])
    plan = FundResumePlan()
    select_recovery(job, plan, NOW)
    assert [item["job_id"] for item in plan.cancellations] == ["b", "a"]
    assert plan.child_ids == ["b", "a"]
    assert not plan.recoveries
    assert job.checkpoint_json["agent_recovery"]["status"] == "cancelled"
    assert job.updated_at == NOW
