"""Check when archived documents can replace a new download."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.market_data.contracts import EvidenceGrade
from research_system.market_data.research_archive import (
    ArchiveCandidate,
    ArchiveEvidenceError,
    ResearchArchiveCollector,
    ResearchDocumentStore,
)

CUTOFF = datetime(2026, 11, 9, 15, tzinfo=UTC)
TEXT = "688012 发布年度报告，披露营业成本和业绩变动，相关情况详见公告。" * 5
PDF = ArchiveCandidate(
    url="https://www.cninfo.com.cn/finalpage/2026-10-15/1225122999.PDF",
    published_at=CUTOFF - timedelta(days=25),
    publisher_document_id="1225122999",
    listing_url="https://www.cninfo.com.cn/new/disclosure",
    listing_hash="b" * 64,
    immutable_attachment=True,
    security_code="688012",
)


def document_transport(content: bytes) -> Mock:
    http = Mock()
    response = http.get.return_value
    response.status_code = 200
    response.iter_content.return_value = [content[:7], content[7:]]
    return http


@pytest.mark.parametrize("fault", ["bad_date", "missing_text", "modified_after_cutoff"])
def test_unverified_index_fetches_attachment_again(tmp_path: Path, fault: str) -> None:
    http = document_transport(b"%PDF-1.4 offline")
    store = ResearchDocumentStore(tmp_path)
    collector = ResearchArchiveCollector(
        store=store, http=http, clock=lambda: CUTOFF + timedelta(days=1)
    )
    with (
        patch("research_system.market_data.research_archive.PdfReader"),
        patch(
            "research_system.market_data.research_archive.extract_pdf_text",
            return_value=(TEXT, {"extractor": "pypdf"}),
        ),
    ):
        first = collector.archive(
            PDF, dimension="15_events", cutoff_at=CUTOFF, symbol="688012.SH"
        )
        cached = store.lookup_immutable_url(PDF.url)
        assert cached is not None
        if fault == "bad_date":
            cached["publisher_published_at"] = "unreadable"
        elif fault == "missing_text":
            Path(cached["text_extraction"]["text_content_ref"]).unlink()
        else:
            cached["publisher_modified_at"] = (
                CUTOFF + timedelta(seconds=1)
            ).isoformat()
        store.index_immutable_url(url=PDF.url, record=cached)
        second = collector.archive(
            PDF, dimension="15_events", cutoff_at=CUTOFF, symbol="688012.SH"
        )
        reused = collector.archive(
            PDF, dimension="15_events", cutoff_at=CUTOFF, symbol="688012.SH"
        )
    assert first == second
    assert second.grade == EvidenceGrade.B
    assert reused.metadata["pre_download_reused"] is True
    assert http.get.call_count == http.get.return_value.close.call_count == 2


def test_undated_response_finishing_after_cutoff_is_not_backdated(
    tmp_path: Path,
) -> None:
    http = document_transport(
        f"<html><meta charset='utf-8'><article>{TEXT}</article></html>".encode()
    )
    clock = Mock(side_effect=[CUTOFF, CUTOFF + timedelta(microseconds=1)])
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path), http=http, clock=clock
    )
    with pytest.raises(ArchiveEvidenceError) as error:
        collector.archive(
            ArchiveCandidate("https://www.cninfo.com.cn/article/123.html"),
            dimension="15_events",
            cutoff_at=CUTOFF,
            symbol="688012.SH",
        )
    assert error.value.code == "archive_publication_unknown"
    http.get.return_value.close.assert_called_once_with()
    assert list(tmp_path.iterdir()) == []


def test_historical_html_needs_both_document_id_and_version_time(
    tmp_path: Path,
) -> None:
    html = f"""<html><head><meta charset="utf-8"><title>年度公告</title>
    <meta name="articleid" content="123">
    <meta name="article:published_time" content="2026-11-06T07:00:00Z">
    <meta name="article:modified_time" content="2026-11-08T08:30:00Z">
    </head><body><article>{TEXT}</article></body></html>"""
    http = document_transport(html.encode())
    collector = ResearchArchiveCollector(
        store=ResearchDocumentStore(tmp_path),
        http=http,
        clock=lambda: CUTOFF + timedelta(days=1),
    )
    candidate = ArchiveCandidate("https://www.cninfo.com.cn/article/123.html")
    document = collector.archive(
        candidate, dimension="15_events", cutoff_at=CUTOFF, symbol="688012.SH"
    )
    assert document.grade == EvidenceGrade.B
    assert document.title == "年度公告"
    assert document.metadata["publisher_document_id"] == "123"
    assert (
        document.metadata["proof_basis"]
        == "publisher_document_id_and_declared_version_time"
    )
    assert candidate.title == ""
    http.get.return_value.iter_content.return_value = [
        html.replace('name="articleid"', 'name="other"').encode()
    ]
    with pytest.raises(ArchiveEvidenceError) as error:
        collector.archive(
            candidate, dimension="15_events", cutoff_at=CUTOFF, symbol="688012.SH"
        )
    assert error.value.code == "historical_version_unproven"
    assert http.get.return_value.close.call_count == 2
