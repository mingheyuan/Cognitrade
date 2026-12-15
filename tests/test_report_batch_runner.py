from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from unittest.mock import Mock

import pytest

from research_system.contracts.report_jobs import ReportJobProgress, ReportJobRequest
from research_system.strategies.contracts import StrategyDocumentV1
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import (
    OrchestrationJob,
    StrategyAssignment,
    StrategyVersion,
)
from research_system.strategies.reports.batch_runner import (
    DayResult,
    ReportBatchRunner,
    ReportDay,
    pinned_fund_bundle,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope


@pytest.fixture
def daily() -> Iterator[tuple[ReportBatchRunner, ReportDay, Mock]]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    store = ReportJobStore(database, StrategyRepository(), "worker")
    gateway = Mock()
    runner = ReportBatchRunner(store, gateway, 21600)
    request = ReportJobRequest(
        assignment_id="assignment", dates=["2026-08-03", "2026-08-04"], fund_bundle_id="explicit",
        fund_bundle_ids={"2026-08-03": "first", "2026-08-04": "second"},
    )
    try:
        with database.session() as session:
            job = OrchestrationJob(
                tenant_id="org", user_id="owner", job_type="daily_report", idempotency_key="batch-test",
                request_json=request.to_db(), lease_owner="worker",
                progress_json=ReportJobProgress(
                    current_date="2026-08-03", report_set_ids=["report-2"], batches={"2026-08-04": "batch-2"},
                ).to_db(),
            )
            session.add(job)
            session.flush()
            day = ReportDay(
                job.id, request, date(2026, 8, 3), OwnerScope("org", "owner", "actor"),
                StrategyAssignment(fund_code="020464"), StrategyVersion(), StrategyDocumentV1(),
                "pin", "uzi-pin", None, None, None,
            )
        yield runner, day, gateway
    finally:
        database.close()


def test_node_retry_keeps_date_specific_binding_and_full_rerun_uses_explicit_input(
    daily: tuple[ReportBatchRunner, ReportDay, Mock],
) -> None:
    runner, day, gateway = daily
    day.request.retry = True
    assert pinned_fund_bundle(day.request, day.as_of) == "first"
    day.request.full_rerun = True
    assert pinned_fund_bundle(day.request, day.as_of) == "explicit"
    gateway.resolve_fund_input.return_value = {
        "frozen": {"fund_bundle_id": "bound", "source_artifact_id": "artifact"}, "fund_payload": {"score": 1},
    }
    fund = runner.resolve_bundle(day, "explicit")
    assert fund.source_artifact_id == "artifact" and fund.bundle_id == "bound" and fund.verified
    gateway.resolve_fund_input.assert_called_once_with(
        fund_code="020464", as_of_date=day.as_of, fund_bundle_id="explicit", tenant_id="org", user_id="owner",
    )
    with runner.jobs.database.session() as session:
        job = session.get(OrchestrationJob, day.job_id)
        assert job is not None
        stored = ReportJobRequest.from_db(job.request_json)
        assert stored.fund_bundle_ids == day.request.fund_bundle_ids == {
            "2026-08-03": "bound", "2026-08-04": "second",
        }


def test_repeated_settlement_preserves_siblings_and_counts_only_executed_timings(
    daily: tuple[ReportBatchRunner, ReportDay, Mock],
) -> None:
    runner, day, _ = daily
    runner.record_inflight_batch(day.job_id, day.as_of, "report-1", None)
    runner.record_inflight_batch(day.job_id, day.as_of, "report-1", "batch-1")
    batch = {
        "status": "completed_partial", "batch_id": "batch-1",
        "holdings": [
            {"status": "failed", "symbol": "A", "child_run_id": "run", "failure_reason_code": "timeout",
             "execution_metrics": {"persistence_seconds": 0.75}},
            {"status": "completed", "symbol": "B", "canonical_reused": True, "cache_reason": "identical",
             "execution_metrics": {"persistence_seconds": 10}},
        ],
    }
    for _attempt in range(2):
        runner.record_batch_execution_progress(day.job_id, batch, stopping=False)
    with runner.jobs.database.session() as session:
        job = session.get(OrchestrationJob, day.job_id)
        assert job is not None and job.lease_until is not None
        progress = ReportJobProgress.from_db(job.progress_json)
        assert progress.batches == {"2026-08-03": "batch-1", "2026-08-04": "batch-2"}
        assert progress.report_set_ids == ["report-2", "report-1"]
        assert progress.holding_completed == progress.holding_total == 2
        assert progress.cache_hit_count == 1 and progress.cache_reason == "identical"
        assert progress.persistence_seconds == 0.75
        assert progress.retry_history == [{
            "as_of_date": "2026-08-03", "batch_id": "batch-1", "symbol": "A", "child_run_id": "run",
            "failure_reason_code": "timeout",
        }]


def test_settled_day_does_not_claim_or_submit_children(daily: tuple[ReportBatchRunner, ReportDay, Mock]) -> None:
    runner, day, gateway = daily
    completed = DayResult("report", None, [], "final", 1.0)
    unused = Mock(side_effect=AssertionError("day already settled"))
    result = runner.run_day(
        job_id=day.job_id, request=day.request, as_of=day.as_of, previous_batch_id=None,
        prepare=Mock(return_value=completed), reserve=unused, publish=unused, wait=unused, record=unused, finalize=unused,
    )
    assert result is completed
    gateway.create_batch.assert_not_called()
