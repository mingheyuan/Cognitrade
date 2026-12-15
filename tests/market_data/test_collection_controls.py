"""Collection controls retain published and unrelated job state."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from research_system.market_data.collection_controls import (
    parse_retry_scope,
    queue_agent_recovery,
    request_cancellation,
)
from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.models import MarketDataCollectionJob


def test_retry_scope_normalizes_members_without_changing_the_selector() -> None:
    symbols, dimensions = parse_retry_scope(
        [" 600519.sh ", "600519.SH", ""], [" 2_kline ", "2_kline", " "], DEFAULT_DIMENSION_REGISTRY,
    )
    assert symbols == {"600519.SH"}
    assert dimensions == {"2_kline"}
    with pytest.raises(CollectionJobError) as rejected:
        parse_retry_scope(None, ["absent"], DEFAULT_DIMENSION_REGISTRY)
    assert rejected.value.code == "collection_retry_scope_invalid"
    assert rejected.value.status_code == 422


@pytest.mark.parametrize("status", ["running", "queued", "failed", "cancelled"])
def test_terminal_job_only_signals_active_recovery(status: str) -> None:
    job = MarketDataCollectionJob(
        status="partial", cancel_requested=False,
        checkpoint_json={"agent_recovery": {"status": status, "attempted": 3}, "other": 5},
    )
    previous = deepcopy(job.checkpoint_json)
    signal = request_cancellation(Mock(spec=Session), job)
    assert job.status == "partial"
    assert not job.cancel_requested
    if status in {"queued", "running"}:
        assert signal
        assert job.checkpoint_json["agent_recovery"]["status"] == "cancelling"
        assert job.checkpoint_json["agent_recovery"]["attempted"] == 3
        assert job.checkpoint_json["other"] == 5
        assert "cancel_requested_at" in job.checkpoint_json["agent_recovery"]
    else:
        assert not signal
        assert job.checkpoint_json == previous


def test_recovery_cannot_replace_publication_checkpoint() -> None:
    job = MarketDataCollectionJob(
        status="succeeded", dimensions_json=list(DEFAULT_DIMENSION_REGISTRY.dimension_ids),
        checkpoint_json={"publication": {"status": "published"}, "publication_candidate": {"proposal_hash": "p"}},
    )
    original = deepcopy(job.checkpoint_json)
    with pytest.raises(CollectionJobError) as rejected:
        queue_agent_recovery(job, "operator", DEFAULT_DIMENSION_REGISTRY)
    assert rejected.value.code == "agent_recovery_bundle_frozen"
    assert rejected.value.status_code == 409
    assert job.checkpoint_json == original
