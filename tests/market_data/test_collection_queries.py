"""Collection query projections remain separate from worker transitions."""

from datetime import date
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from research_system.market_data.collection_queries import (
    collection_job_payload,
    load_daily_results,
    parse_publication_fields,
    parse_task_payload,
    summarize_results,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataSnapshot,
)

DAY = date(2026, 3, 15)


def test_only_latest_attempt_per_day_contributes_to_summary() -> None:
    engine = create_engine("sqlite://")
    MarketDataCollectionTaskResult.metadata.tables[
        MarketDataCollectionTaskResult.__tablename__
    ].create(engine)
    task = MarketDataCollectionTask(
        id="task", start_date=DAY, end_date=date(2026, 3, 16)
    )
    with Session(engine) as session:
        for day, attempt, status in [
            (16, 1, "skipped"),
            (15, 2, "data_gap"),
            (15, 1, "succeeded"),
        ]:
            session.add(
                MarketDataCollectionTaskResult(
                    task_id=task.id,
                    as_of_date=date(2026, 3, day),
                    attempt=attempt,
                    status=status,
                )
            )
        rows = load_daily_results(session, [task])[task.id]
        assert [(r.as_of_date.day, r.attempt) for r in rows] == [(15, 2), (16, 1)]
        assert summarize_results(rows) == {
            "total": 2,
            "strict": 0,
            "degraded": 0,
            "skipped": 1,
            "failed": 1,
            "by_status": {"data_gap": 1, "skipped": 1},
        }


def test_list_projection_does_not_query_or_include_task_details() -> None:
    session = Mock(spec=Session)
    job = MarketDataCollectionJob(
        id="job",
        start_date=DAY,
        end_date=DAY,
        max_concurrency=1,
        status="running",
        symbols_json=["600000.SH"],
        dimensions_json=["3_macro"],
        progress_json={"schema_version": "1"},
        checkpoint_json={},
    )
    payload = collection_job_payload(session, job, include_tasks=False)
    session.scalars.assert_not_called()
    assert payload["progress"] == {}
    assert payload["tasks"] == []
    assert payload["publication_status"] == "collecting"


def test_most_recent_attempt_and_most_recent_snapshot_may_differ() -> None:
    task = MarketDataCollectionTask(
        id="task",
        start_date=DAY,
        end_date=date(2026, 3, 16),
        status="partial",
        last_error_code="strict_contract_gap",
    )
    first = MarketDataCollectionTaskResult(
        status="degraded",
        snapshot_id="earlier",
        metrics_json={"reason_code": "earlier"},
    )
    last = MarketDataCollectionTaskResult(
        status="data_gap", metrics_json={"reason_code": "last"}
    )
    payload = parse_task_payload(task, [first, last], {})
    assert payload["snapshot_id"] == "earlier"
    assert payload["reason_code"] == "last"
    assert payload["resolution_status"] == "audit_only"
    assert payload["degraded_count"] == 1


def test_snapshot_diagnostics_do_not_overwrite_recorded_metrics() -> None:
    task = MarketDataCollectionTask(
        id="task",
        start_date=DAY,
        end_date=DAY,
        status="failed",
        last_error_code="data_gap",
        last_error_message="collector reported data_gap",
    )
    result = MarketDataCollectionTaskResult(
        status="data_gap",
        snapshot_id="snap",
        metrics_json={"raw_data_present": False},
    )
    snapshot = MarketDataSnapshot(
        payload_json={"raw": {"a": 0}},
        validation_json={"semantic_errors": ["missing price", "missing time"]},
    )
    payload = parse_task_payload(task, [result], {"snap": snapshot})
    assert payload["error_message"] == "missing price; missing time"
    assert payload["raw_data_present"] is True
    assert result.metrics_json == {"raw_data_present": False}


@pytest.mark.parametrize("recovery", ["queued", "running", "cancelling"])
def test_recovery_hides_an_unconfirmed_candidate(recovery: str) -> None:
    job = MarketDataCollectionJob(status="partial")
    checkpoint = {
        "agent_recovery": {"status": recovery},
        "publication_candidate": {"degraded": True},
    }
    fields = parse_publication_fields(job, checkpoint)
    assert fields["freeze_status"] == "awaiting_recovery"
    assert fields["publication_candidate"] is None
    assert fields["can_confirm_freeze"] is False
    assert (
        parse_publication_fields(
            job, {**checkpoint, "publication": {"status": "published"}}
        )["freeze_status"]
        == "frozen"
    )
