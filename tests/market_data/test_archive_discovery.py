"""Discovery cache, request bounds and failure isolation without network access."""

from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from research_system.market_data.research_archive import (
    ArchiveCandidate,
    ArchiveEvidenceError,
    ResearchArchiveCollector,
    ResearchDocumentStore,
)
from tests.market_data.pit_fixtures import NOW


def test_macro_search_reuses_success_and_failure_per_cutoff_date(
    tmp_path: Path,
) -> None:
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path), http=Mock()
    )
    with patch.object(
        collector, "_official_candidates", side_effect=[TimeoutError("slow"), []]
    ) as official:
        results = [
            collector.collect(
                dimension="3_macro",
                symbol="600519.SH",
                subject="company",
                cutoff_at=NOW + timedelta(days=day),
            )
            for day in [0, 0, 1, 1]
        ]
    assert official.call_count == 2
    assert [row["attempts"][0]["status"] for row in results] == [
        "failed",
        "failed",
        "completed",
        "completed",
    ]
    assert all(row["status"] == "evidence_gap" for row in results)


def test_cached_macro_result_remains_available_after_circuit_opens(
    tmp_path: Path,
) -> None:
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path), http=Mock()
    )
    with patch.object(
        collector, "_official_candidates", side_effect=TimeoutError("fixture")
    ) as official:
        attempts = [
            collector.collect(
                dimension="3_macro",
                symbol="600519.SH",
                subject="company",
                cutoff_at=NOW + timedelta(days=day),
            )["attempts"][0]
            for day in [0, 1, 2, 3, 0]
        ]
    assert official.call_count == 3
    assert [item["status"] for item in attempts] == ["failed"] * 3 + [
        "skipped",
        "failed",
    ]
    assert attempts[3]["reason"] == "official_search_circuit_open"
    assert attempts[0] == attempts[4]


def test_cancelled_discovery_does_not_start_browser_or_documents(
    tmp_path: Path,
) -> None:
    browser = Mock()
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path), http=Mock(), browser_adapter=browser
    )
    cancelled = Event()
    cancelled.set()
    with (
        patch.object(collector, "_official_candidates") as official,
        patch.object(collector, "archive") as archive,
    ):
        report = collector.collect(
            dimension="3_macro",
            symbol="600519.SH",
            subject="company",
            cutoff_at=NOW,
            cancellation=cancelled,
        )
    assert report["attempts"] == []
    official.assert_not_called()
    browser.collect_many.assert_not_called()
    archive.assert_not_called()


def test_targeted_document_preserves_metadata_without_visiting_extra_candidates(
    tmp_path: Path,
) -> None:
    browser = Mock()
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path), http=Mock(), browser_adapter=browser
    )
    match = ArchiveCandidate(
        "https://www.pbc.gov.cn/release/123456.html", publisher_document_id="match"
    )
    with (
        patch.object(
            collector,
            "_official_candidates",
            return_value=[
                ArchiveCandidate("https://www.pbc.gov.cn/release/000000.html"),
                match,
            ],
        ),
        patch.object(
            collector,
            "archive",
            side_effect=ArchiveEvidenceError("fixture", "rejected"),
        ) as archive,
    ):
        report = collector.collect(
            dimension="3_macro",
            symbol="600519.SH",
            subject="company",
            cutoff_at=NOW,
            requested_urls=[match.url, match.url],
        )
    assert report["status"] == "evidence_gap"
    assert report["requested_urls"] == [match.url]
    archive.assert_called_once()
    assert archive.call_args.args == (match,)
    assert report["attempts"][-1]["retryable"] is False
    browser.collect_many.assert_not_called()
