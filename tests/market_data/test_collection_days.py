"""Day-level diagnostics and checkpoint policy for equity collection."""

from datetime import date
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from research_system.market_data.collection_tasks import (
    TaskAttempt,
    collection_failure_details,
)
from research_system.market_data.contracts import SnapshotIngestInput
from research_system.market_data.ingestion import SnapshotIngestionError
from research_system.market_data.models import (
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)


def test_failure_details_keep_the_field_path_and_omit_the_response() -> None:
    with pytest.raises(ValidationError) as failure:
        SnapshotIngestInput.model_validate({"symbol": ["private text"]})
    code, message, retryable = collection_failure_details(failure.value, stage="adapter")
    assert code == "adapter_validation_error"
    assert "symbol[string_type]" in message
    assert "private text" not in message
    assert retryable is False
    assert collection_failure_details(SnapshotIngestionError("private text"), stage="ingestion") == (
        "ingestion_rejected", "ingestion rejected the snapshot (SnapshotIngestionError)", False,
    )
    assert collection_failure_details(TimeoutError("private text"), stage="ingestion") == (
        "ingestion_unexpected_error", "ingestion failed with TimeoutError", True,
    )


@pytest.mark.parametrize("number", [1, 2, 3])
def test_partial_attempt_preserves_date_order_and_releases_lease(number: int) -> None:
    task = MarketDataCollectionTask(
        id="task", dimension="0_basic", attempt_count=number, max_attempts=3, lease_owner="worker",
    )
    attempt = TaskAttempt(Mock(), task, Mock(), Mock(), Mock(), {}, {})
    for day, status in [(4, "skipped"), (5, "failed")]:
        attempt.track_progress(MarketDataCollectionTaskResult(
            task_id="task", as_of_date=date(2025, 3, day), attempt=number, status=status, retryable=day == 5,
        ))
    attempt.last_error_code = "provider_error"
    attempt.last_error_message = "timeout"
    attempt.finish_attempt()
    assert task.status == "partial"
    assert task.retryable is True
    assert task.last_error_code == "provider_error"
    assert task.checkpoint_json["attempt"] == number
    assert task.checkpoint_json["finished_dates"] == ["2025-03-04", "2025-03-05"]
    assert task.lease_owner is None
    assert (task.next_retry_at is not None) == (number < task.max_attempts)
