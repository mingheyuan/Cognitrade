"""The archive keeps independent receipts and never writes after a lease loss."""

from collections.abc import Iterator
from datetime import date
from threading import Event
from unittest.mock import Mock, patch

import pytest

from research_system.market_data import (
    collection_archive,
    native_postfetch,
    quant_auxiliary,
    research_enrichment,
)
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.models import MarketDataCollectionJob
from research_system.persistence.database import StrategyDatabase


@pytest.fixture
def archive_job() -> Iterator[tuple[MarketDataCollectionCoordinator, str]]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    coordinator = MarketDataCollectionCoordinator(
        database, collector=Mock(), archive_collector=Mock(), settings=Mock(),
        research_provider=Mock(), postfetch_sources=Mock(), quant_auxiliary_source=Mock(),
    )
    try:
        job = coordinator.create_job(
            tenant_id="tenant", user_id="user", actor_id="user", symbols=["688041.SH"],
            start_date=date(2025, 4, 11), end_date=date(2025, 4, 11), dimensions=["3_macro"],
            include_research_archive=True, submit=False,
        )
        yield coordinator, job["id"]
    finally:
        coordinator.close()
        database.close()


def test_stage_failures_keep_sibling_receipts(archive_job: tuple[MarketDataCollectionCoordinator, str]) -> None:
    class DocumentFailure(Exception):
        code = "document_unavailable"

    coordinator, key = archive_job
    with (
        patch.object(coordinator.leases, "fence_collection_worker", return_value=True),
        patch.object(native_postfetch, "run_collection_postfetch", side_effect=TimeoutError("late")),
        patch.object(collection_archive, "recover_research_documents", side_effect=DocumentFailure("missing")),
        patch.object(research_enrichment, "run_research_enrichment", side_effect=ValueError("invalid")),
        patch.object(quant_auxiliary, "collect_job_quant_auxiliary_inputs", return_value={"status": "completed"}),
        patch.object(collection_archive, "record_runtime_failure") as failures,
    ):
        stages = coordinator.archive.run_stages(key, worker_id="worker", cancellation=Event())

    assert [call.args[0] for call in failures.call_args_list] == [
        "market.postfetch", "market.archive", "market.research_stage",
    ]
    assert stages["native_postfetch"]["reason_code"] == "TimeoutError"
    assert stages["research_archive"]["reason_code"] == "document_unavailable"
    assert stages["research_enrichment"]["reason_code"] == "ValueError"
    assert stages["native_quant_auxiliary"]["status"] == "completed"
    with coordinator.database.session() as session:
        job = session.get_one(MarketDataCollectionJob, key)
        for name, receipt in stages.items():
            assert job.progress_json[name] == job.checkpoint_json[name] == receipt


def test_lease_loss_during_postfetch_blocks_completion_and_archive(
    archive_job: tuple[MarketDataCollectionCoordinator, str],
) -> None:
    coordinator, key = archive_job
    with (
        patch.object(coordinator.leases, "fence_collection_worker", side_effect=[True, True, False, False]),
        patch.object(native_postfetch, "run_collection_postfetch", return_value={"status": "completed"}),
        patch.object(collection_archive, "recover_research_documents") as acquire,
    ):
        stages = coordinator.archive.run_stages(key, worker_id="worker", cancellation=Event())

    acquire.assert_not_called()
    assert list(stages) == ["native_postfetch"]
    assert stages["native_postfetch"]["status"] == "running"
    with coordinator.database.session() as session:
        job = session.get_one(MarketDataCollectionJob, key)
        assert job.progress_json["native_postfetch"] == stages["native_postfetch"]
        assert "research_archive" not in job.checkpoint_json
