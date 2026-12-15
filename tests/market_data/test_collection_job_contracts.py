from __future__ import annotations

import pytest
from pydantic import ValidationError

from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
)
from research_system.market_data.contracts import canonical_hash


def test_equity_identity_ignores_version_order_and_duplicates_but_preserves_archive_scope() -> None:
    old = {"symbols": ["aa", "BB", "aa"], "dimensions": ["2_kline", "0_basic"]}
    new = {"symbols": ["BB", "AA"], "dimensions": ["0_basic", "2_kline"], "schema_version": "1"}
    first = CollectionJobRequest.from_db(old)
    second = CollectionJobRequest.from_db(new)
    assert canonical_hash(first.equity_identity()) == canonical_hash(second.equity_identity())
    assert first.public_payload() == old
    second.include_research_archive = True
    assert first.equity_identity() != second.equity_identity()


def test_fund_identity_retains_original_dimensions_and_null_fields() -> None:
    original = {
        "fund_code": "110011", "equity_dimensions": ["2_kline", "0_basic"],
        "top_n": 10, "subscription_id": None,
    }
    stored = CollectionJobRequest.from_db(original).to_db()
    assert stored == {"schema_version": "1", **original}
    assert canonical_hash(CollectionJobRequest.from_db(stored).public_payload()) == canonical_hash(original)


def test_settlement_keeps_independent_stage_receipts_without_inventing_missing_stages() -> None:
    stages = {
        "provider": {"phase": "persisting", "symbol": None, "total": 22},
        "research_archive": {"status": "partial", "deadline_exceeded": True, "failed": 1},
        "research_enrichment": {"status": "completed", "groups": [{"key": "a"}]},
        "native_postfetch": {"status": "not_run", "started_at": None},
    }
    prior = CollectionJobProgress.from_db({**stages, "total": 22, "completed": 0})
    settled = prior.equity_settlement(completed=22, total=22, by_status={"succeeded": 22})
    assert settled.research_archive is not None and settled.research_archive.failed_at_deadline
    assert settled.public_payload() == {
        **stages, "completed": 22, "total": 22, "by_status": {"succeeded": 22},
    }
    assert prior.completed == 0
    assert CollectionJobProgress.from_db(settled.to_db()).public_payload() == settled.public_payload()


@pytest.mark.parametrize("failed", [0, None])
def test_expiry_without_recorded_failures_does_not_downgrade_job(failed: int | None) -> None:
    archive: dict[str, int | bool] = {"deadline_exceeded": True}
    if failed is not None:
        archive["failed"] = failed
    progress = CollectionJobProgress.from_db({"research_archive": archive})
    assert progress.research_archive is not None
    assert not progress.research_archive.failed_at_deadline


def test_forward_versions_are_not_silently_rewritten() -> None:
    with pytest.raises(ValidationError, match="schema_version"):
        CollectionJobRequest.from_db({"schema_version": "2"})
    with pytest.raises(ValidationError, match="schema_version"):
        CollectionJobProgress.from_db({"schema_version": 1})


def test_invalid_research_receipt_reports_path_without_echoing_input() -> None:
    with pytest.raises(ValidationError) as caught:
        CollectionJobProgress.from_db({"research_archive": {"failed": "confidential"}})
    assert caught.value.errors()[0]["loc"] == ("research_archive", "failed")
    assert "confidential" not in str(caught.value)
