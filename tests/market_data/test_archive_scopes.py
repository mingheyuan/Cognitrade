"""Offline scope and worker lifetime checks for explicitly requested document recovery."""

from collections.abc import Iterator
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.market_data.research_archive import ArchiveEvidenceError
from research_system.market_data.research_collection import recover_research_documents
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, ingest_complete_set


@pytest.fixture
def archive_db() -> Iterator[StrategyDatabase]:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    with database.session() as session:
        ingest_complete_set(session)
        session.add(
            MarketDataCollectionJob(
                id="job",
                tenant_id="tenant",
                user_id="owner",
                requested_by="owner",
                idempotency_key="sample",
                start_date=AS_OF,
                end_date=AS_OF,
                max_concurrency=1,
            )
        )
        session.flush()
        for dimension in ("6_research", "7_industry"):
            session.add(
                MarketDataCollectionTask(
                    id=dimension,
                    dimension=dimension,
                    job_id="job",
                    symbol="600519.SH",
                    market="CN_EQUITY",
                    exchange_timezone="Asia/Shanghai",
                    start_date=AS_OF,
                    end_date=AS_OF,
                )
            )
    try:
        yield database
    finally:
        database.close()


def test_cancelled_or_invalid_scope_never_starts_a_source(
    archive_db: StrategyDatabase, tmp_path: Path
) -> None:
    settings = SimpleNamespace(workspace_root=tmp_path)
    source = Mock()
    stopped = Event()
    stopped.set()
    progress: list[dict[str, object]] = []
    result = recover_research_documents(
        archive_db,
        job_id="job",
        registry=DEFAULT_DIMENSION_REGISTRY,
        settings=settings,
        cancellation=stopped,
        archive_collector=source,
        progress_callback=progress.append,
        task_ids=["7_industry", "7_industry"],
    )
    assert result["attempted"] == result["failed"] == 1
    assert result["attempts"][0]["reason"] == "collection_cancelled"
    assert [step["completed"] for step in progress] == [1]
    with pytest.raises(ArchiveEvidenceError) as error:
        recover_research_documents(
            archive_db,
            job_id="job",
            settings=settings,
            registry=DEFAULT_DIMENSION_REGISTRY,
            archive_collector=source,
            task_ids=["6_research", "foreign"],
        )
    assert error.value.code == "research_archive_task_scope_invalid"
    source.collect.assert_not_called()


def test_requested_urls_keep_order_and_do_not_expand_to_another_dimension(
    archive_db: StrategyDatabase, tmp_path: Path
) -> None:
    urls = ["https://pdf.dfcfw.com/second", "https://pdf.dfcfw.com/first"]
    with archive_db.session() as session:
        job = session.get(MarketDataCollectionJob, "job")
        assert job is not None
        job.request_json = {
            "research_document_requests": [
                {"dimension": "6_research", "url": url} for url in urls
            ]
        }
    source = Mock()
    source.collect.return_value = {
        "status": "evidence_gap",
        "evidence": [],
        "attempts": [],
    }
    result = recover_research_documents(
        archive_db,
        job_id="job",
        settings=SimpleNamespace(workspace_root=tmp_path),
        registry=DEFAULT_DIMENSION_REGISTRY,
        archive_collector=source,
    )
    assert result["attempted"] == 1
    source.collect.assert_called_once()
    assert source.collect.call_args.kwargs["dimension"] == "6_research"
    assert source.collect.call_args.kwargs["requested_urls"] == urls
    assert source.collect.call_args.kwargs["limit"] == 2
