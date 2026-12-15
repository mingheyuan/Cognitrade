from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from research_system.contracts.report_jobs import (
    ReportJobProgress,
    ReportJobRequest,
    ReportStageFields,
)
from research_system.strategies.contracts import BacktestMode, JobStatus
from research_system.strategies.models import OrchestrationJob
from tests import test_report_orchestration as fixtures


@pytest.mark.parametrize("selection", [{}, {"retry_symbols": None}, {"retry_symbols": []}])
def test_v0_preserves_selection_presence_and_live_policy(selection: dict[str, object]) -> None:
    data = {"assignment_id": "a", "dates": ["2026-08-03"], **selection}
    request = ReportJobRequest.from_db(data)

    assert request.effective_date_policy == "live_cutoff"
    assert request.to_db() == {"schema_version": "1", **data}
    assert ReportJobRequest.from_db(request.to_db()).public_payload() == data
    assert "schema_version" not in data


def test_legacy_progress_preserves_failure_and_prior_reports() -> None:
    data = {
        "current_date": None,
        "batches": {"2026-08-03": "b1"},
        "report_outcomes": {"2026-08-03": {"status": "final", "report_set_id": "r1", "coverage": 1}},
        "errors": [{"as_of_date": "2026-08-04", "type": "TimeoutError", "message": "expired"}],
        "diagnostics": {"worker": "a"},
    }
    progress = ReportJobProgress.from_db(data)
    assert progress.errors[0].failure_reason_code is None
    assert progress.report_outcomes["2026-08-03"].status == "final"
    assert ReportJobProgress.from_db(progress.to_db()).public_payload() == data


def test_observations_replace_only_the_current_worker_fields() -> None:
    progress = ReportJobProgress.from_db({
        "current_date": "2026-08-04", "report_set_ids": ["r1"],
        "persistence_seconds": 1.2, "cancellation_error": "old",
        "workflow_phase": "old", "request_timing": {"elapsed": 5},
    })
    observed = ReportStageFields.model_validate({"request_phase": None, "raw_bundle": "private"})
    stored = progress.store_batch_observation(observed, persistence_seconds=None, cancellation_error=None)
    assert stored == {
        "schema_version": "1", "current_date": "2026-08-04", "report_set_ids": ["r1"], "request_phase": None,
    }


def test_bad_record_has_a_field_path_without_private_input() -> None:
    with pytest.raises(ValidationError) as caught:
        ReportJobProgress.from_db({"batches": {"2026-08-03": ["secret"]}})
    assert caught.value.errors()[0]["loc"] == ("batches", "2026-08-03")
    assert "secret" not in str(caught.value)


def test_unknown_version_does_not_enter_legacy_migration() -> None:
    with pytest.raises(ValidationError, match="schema_version"):
        ReportJobRequest.from_db({"schema_version": "2", "assignment_id": "a", "dates": ["2026-08-03"]})


def test_create_and_retry_version_the_storage_only() -> None:
    case = fixtures.ReportOrchestrationTests()
    case.setUp()
    try:
        assignment = case.strategies.create_assignment(
            case.owner, strategy_id=case.strategy_id, fund_code="110011",
            fund_name="基金110011", mode=BacktestMode.FUND_ONLY,
        )
        with patch.object(case.orchestration, "_submit"):
            job = case.orchestration.create_job(
                case.owner, assignment_id=assignment["id"], source_run_id="source-a",
                start_date=date(2026, 8, 3), end_date=date(2026, 8, 4),
            )
            with case.database.session() as session:
                row = session.get(OrchestrationJob, job["id"])
                assert row is not None
                assert row.request_json == {"schema_version": "1", **job["request"]}
                assert row.progress_json == {"schema_version": "1", **job["progress"]}
                assert "schema_version" not in job["request"]
                assert "schema_version" not in job["progress"]
                row.status = JobStatus.FAILED.value
                row.request_json = job["request"]
                row.progress_json = {**job["progress"], "failed_symbols": ["600001"]}
            retry = case.orchestration.retry(case.owner, job["id"])
        loaded = case.orchestration.get_job(case.owner, job["id"])
        assert loaded["request"] == retry["request"]
        assert loaded["progress"] == retry["progress"]
        assert loaded["request"]["retry_symbols"] == ["600001"]
        assert "schema_version" not in loaded["request"]
        assert "schema_version" not in loaded["progress"]
        with case.database.session() as session:
            row = session.get(OrchestrationJob, job["id"])
            assert row is not None
            assert row.request_json == {"schema_version": "1", **loaded["request"]}
            assert row.progress_json == {"schema_version": "1", **loaded["progress"]}
    finally:
        case.tearDown()
