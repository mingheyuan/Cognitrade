"""Scope and lease boundaries for grouped, point-in-time research."""

from collections.abc import Mapping
from threading import Event
from typing import Protocol
from unittest.mock import patch

import pytest

from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.market_data.research_enrichment import run_research_enrichment
from research_system.persistence.database import StrategyDatabase
from tests.market_data import test_research_enrichment


class _CreateResearchJob(Protocol):
    def __call__(
        self,
        database: StrategyDatabase,
        *,
        cancelled: bool = False,
        dimensions: tuple[str, ...] = ("7_industry",),
    ) -> str: ...


create_research_job: _CreateResearchJob = test_research_enrichment.create_research_job
source = test_research_enrichment.source


@pytest.mark.parametrize(
    ("ids", "status"),
    [([], "not_requested"), (["other-job"], "input_invalid"), ("bad", "input_invalid")],
)
def test_missing_or_invalid_selection_does_not_authorize_job(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
    ids: list[str] | str,
    status: str,
) -> None:
    database, _, _ = source
    job_id = create_research_job(database)
    with (
        patch(
            "research_system.market_data.research_enrichment.request_fact_proposals"
        ) as request,
        patch(
            "research_system.market_data.research_enrichment.persist_fact_revisions"
        ) as persist,
    ):
        result = run_research_enrichment(
            database,
            job_id=job_id,
            registry=DEFAULT_DIMENSION_REGISTRY,
            provider=None,
            task_ids=ids,
            deadline_at=None,
        )
    request.assert_not_called()
    persist.assert_not_called()
    assert result["status"] == status
    with database.session() as session:
        job = session.get(MarketDataCollectionJob, job_id)
        assert job is not None
        assert job.progress_json == {"other_worker_progress": 1}


def test_cancelled_scope_persists_receipt_without_asking_for_a_revision(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
) -> None:
    database, _, _ = source
    job_id = create_research_job(database)
    cancellation = Event()
    cancellation.set()
    with patch(
        "research_system.market_data.research_enrichment.request_fact_proposals"
    ) as request:
        result = run_research_enrichment(
            database,
            job_id=job_id,
            registry=DEFAULT_DIMENSION_REGISTRY,
            provider=None,
            cancellation=cancellation,
            deadline_at=None,
        )
    request.assert_not_called()
    assert result["status"] == "cancelled"
    with database.session() as session:
        job = session.get(MarketDataCollectionJob, job_id)
        assert job is not None
        assert job.progress_json["other_worker_progress"] == 1
        assert job.progress_json["research_enrichment"] == result
        assert job.checkpoint_json["research_enrichment"] == result


def test_receipt_is_isolated_from_the_worker_and_frozen_to_the_selected_task(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
) -> None:
    database, snapshot_id, _ = source
    job_id = create_research_job(
        database, dimensions=("7_industry", "3_macro")
    )
    with database.session() as session:
        task = (
            session.query(MarketDataCollectionTask)
            .filter_by(job_id=job_id, dimension="7_industry")
            .one()
        )
        task_id = task.id
    receipts: list[object] = []
    with (
        patch(
            "research_system.market_data.research_enrichment.request_fact_proposals",
            return_value={"status": "completed", "proposals": []},
        ) as request,
        patch(
            "research_system.market_data.research_enrichment.persist_fact_revisions",
            return_value={"revisions": [], "rejected": []},
        ) as persist,
    ):
        result = run_research_enrichment(
            database,
            job_id=job_id,
            registry=DEFAULT_DIMENSION_REGISTRY,
            provider=None,
            deadline_at=None,
            task_ids=[task_id, task_id],
            progress_callback=receipts.append,
        )
    assert result["status"] == "completed"
    request.assert_called_once()
    persist.assert_called_once()
    assert persist.call_args.kwargs["allowed_snapshot_ids"] == {snapshot_id}
    assert request.call_args.kwargs["inputs"]["_read_only_context"][
        "requested_dimensions"
    ] == ["7_industry"]
    assert len(receipts) == 2
    assert receipts[0] == {**result, "status": "running"}
    assert receipts[1] == result
    assert receipts[1] is not result
