from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from research_system.contracts.report_jobs import ReportJobProgress, ReportJobRequest
from research_system.strategies.contracts import JobStatus
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import OrchestrationJob
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope


@pytest.fixture
def queued() -> Iterator[tuple[ReportJobStore, str, str]]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    store = ReportJobStore(database, StrategyRepository(), "worker-1")
    try:
        with database.session() as session:
            progress = ReportJobProgress(total=1, completed=0)
            job = OrchestrationJob(
                tenant_id="tenant", user_id="user", job_type="daily_report", idempotency_key="test",
                request_json=ReportJobRequest(assignment_id="a", dates=["2026-08-03"]).to_db(),
                progress_json=progress.to_db(),
            )
            session.add(job)
            session.flush()
            attempt = store.new_attempt(session, job, progress, selected_nodes=[])
            job_id, attempt_id = job.id, attempt.id
        yield store, job_id, attempt_id
    finally:
        database.close()


def test_claim_excludes_competing_workers_until_expiry(queued: tuple[ReportJobStore, str, str]) -> None:
    store, job_id, attempt_id = queued
    other = ReportJobStore(store.database, store.repository, "worker-2")
    claim = store.claim_job(job_id, attempt_id)
    assert claim is not None and claim[0].assignment_id == "a" and claim[1].total == 1
    assert other.claim_job(job_id, attempt_id) is None
    assert other.heartbeat(job_id) == JobStatus.CANCELLED.value
    with store.database.session() as session:
        job = session.get(OrchestrationJob, job_id)
        assert job is not None and job.lease_owner == store.worker_id
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    assert other.claim_job(job_id, attempt_id) is not None
    assert store.heartbeat(job_id) == JobStatus.CANCELLED.value


@pytest.mark.parametrize("state", [JobStatus.PAUSED, JobStatus.CANCELLED])
def test_control_settlement_clears_lease_but_only_cancel_finishes_the_job(
    queued: tuple[ReportJobStore, str, str], state: JobStatus,
) -> None:
    store, job_id, attempt_id = queued
    store.claim_job(job_id, attempt_id)
    scope = store.job_scope(job_id)
    with store.database.session() as session:
        job = store.require_job(session, scope, job_id)
        job.cancel_requested = state == JobStatus.CANCELLED
        job.pause_requested = state == JobStatus.PAUSED
    assert store.heartbeat(job_id) == state.value
    store.settle_control_request(job_id, attempt_id, state.value)
    with store.database.session() as session:
        job = store.require_job(session, scope, job_id)
        assert job.lease_owner is None and job.lease_until is None
        assert (job.completed_at is not None) == (state == JobStatus.CANCELLED)
        assert store.job_payload(session, job)["status"] == state.value
        attempt = store.repository.list_attempts(session, job_id)[0]
        assert attempt.status == state.value and attempt.completed_at is not None


def test_job_access_stays_owner_scoped(queued: tuple[ReportJobStore, str, str]) -> None:
    store, job_id, _ = queued
    with store.database.session() as session, pytest.raises(StrategyDomainError) as failure:
        store.require_job(session, OwnerScope("tenant", "another", "actor"), job_id)
    assert failure.value.code == "report_job_not_found"
