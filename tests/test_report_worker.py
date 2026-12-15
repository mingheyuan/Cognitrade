from __future__ import annotations

from datetime import date
from threading import RLock
from unittest.mock import Mock

import pytest

from research_system.contracts.report_jobs import (
    ReportDayOutcome,
    ReportJobError,
    ReportJobProgress,
    ReportJobRequest,
)
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.jobs.worker import (
    ReportAttempt,
    ReportJobWorker,
    parse_job_error,
)
from research_system.strategies.models import JobAttempt, OrchestrationJob
from research_system.strategies.reports.batch_runner import DayResult

pytest_plugins = ["tests.test_report_job_store"]

DAY = "2026-08-03"
NEXT = "2026-08-04"


def test_resume_skips_final_dates_and_keeps_errors_from_other_attempts() -> None:
    current = ReportJobProgress(
        report_outcomes={
            DAY: ReportDayOutcome(status="final", report_set_id="one", coverage=1.0),
            NEXT: ReportDayOutcome(status="blocked", report_set_id="two", coverage=0.0),
        },
        errors=[
            ReportJobError(as_of_date=NEXT, type="TimeoutError", message="expired"),
            ReportJobError(as_of_date="2026-07-31", type="ValueError", message="other"),
        ],
    )
    state = ReportAttempt.start(ReportJobRequest(assignment_id="a", dates=[DAY, NEXT]), current)
    assert state.settled == {DAY}
    assert state.completed == 1
    assert [error.message for error in state.errors] == ["other"]
    state.record_day(NEXT, DayResult("three", "batch", [], "final", 1.0))
    state.merge_day(NEXT, current)
    assert current.complete_report_days == 2 and current.blocked_report_days == 0
    assert current.completed == 2 and current.failed == 0


def test_selected_retry_keeps_other_failed_symbols_and_child_checkpoint() -> None:
    request = ReportJobRequest(assignment_id="a", dates=[DAY], retry=True, retry_symbols=["a"])
    state = ReportAttempt.start(
        request,
        ReportJobProgress(failed_symbols=["a", "z"], report_set_ids=["original"]),
    )
    state.record_day(DAY, DayResult("new", "observed", ["b"], "final_partial", 0.8))
    current = ReportJobProgress(
        report_set_ids=["inflight", "original"], batches={DAY: "recorded"}, current_stage="publishing"
    )
    state.merge_day(DAY, current)
    assert current.batches == {DAY: "recorded"}
    assert current.report_set_ids == ["inflight", "original", "new"]
    assert current.current_stage == "publishing"
    assert current.failed_symbols == ["b", "z"]
    assert state.final_status() == "completed_partial"


@pytest.mark.parametrize("worker_failure", [False, True])
def test_worker_records_failures_and_releases_job(
    queued: tuple[ReportJobStore, str, str],
    worker_failure: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, job_id, attempt_id = queued
    error = StrategyConflict("lost_input", "manifest") if worker_failure else TimeoutError("child expired")
    heartbeat = Mock(side_effect=error) if worker_failure else store.heartbeat
    run_day = Mock(side_effect=error)
    worker = ReportJobWorker(store, RLock(), 1, closed=lambda: False, heartbeat=heartbeat, run_date=run_day)
    try:
        worker.execute_job(job_id, attempt_id)
        assert job_id not in worker.active_jobs
        with store.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            attempt = session.get(JobAttempt, attempt_id)
            assert job is not None and attempt is not None
            assert job.lease_owner is None and job.lease_until is None
            assert job.status == attempt.status == "failed"
            assert job.error_summary == attempt.error_summary == str(error)
            errors = ReportJobProgress.from_db(job.progress_json).errors
            assert len(errors) == 1
            if worker_failure:
                run_day.assert_not_called()
                assert errors[0].failure_reason_code == "lost_input"
                assert "reports.job failed" in caplog.text
            else:
                assert run_day.call_args.args[2] == date.fromisoformat(DAY)
                assert errors[0].failure_reason_code == "timeout"
                assert "reports.daily_task failed" in caplog.text
    finally:
        worker.close()


def test_plain_error_uses_original_type() -> None:
    assert parse_job_error(ValueError("invalid"), DAY).failure_reason_code == "ValueError"
