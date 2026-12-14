from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import patch

from pypdf import PdfWriter

from research_system.market_data.research_archive import (
    ArchiveCandidate,
    ResearchArchiveCollector,
    ResearchDocumentStore,
)


def _pdf_bytes(text: str) -> bytes:
    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(buf)
    return buf.getvalue()


class _FakeResp:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.headers = {"Content-Type": "application/pdf"}
        self._content = content

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size: int = 65536):
        yield self._content

    def close(self):
        return None


class _FakeHttp:
    def __init__(self, content: bytes):
        self.content = content
        self.calls: list[str] = []

    def get(self, url: str, **kwargs):
        self.calls.append(url)
        return _FakeResp(self.content)


def test_immutable_announcement_url_reuses_without_download_and_skips_observed_upper_bound(tmp_path):
    store = ResearchDocumentStore(tmp_path / "docs")
    url = "https://www.cninfo.com.cn/finalpage/2026-10-15/1225122999.PDF"
    pdf_raw = _pdf_bytes("ignored")
    http = _FakeHttp(pdf_raw)
    published_dt = datetime(2026, 10, 15, 0, 0, tzinfo=timezone.utc)
    cutoff_nov9 = datetime(2026, 11, 9, 15, 0, tzinfo=timezone.utc)
    cutoff_nov10 = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
    cutoff_before = datetime(2026, 10, 10, 15, 0, tzinfo=timezone.utc)

    long_text = (
        "688012 投资者关于半导体设备材料成本构成与产能扩张的正式年度公告正文说明。"
        * 5
    )

    with patch(
        "research_system.market_data.research_archive.extract_pdf_text",
        return_value=(long_text, {"extractor": "pypdf", "page_count": 1, "pages_processed": 1, "pages_without_text": []}),
    ):
        collector = ResearchArchiveCollector(
            store=store,
            http=http,
            clock=lambda: datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc),
        )
        candidate = ArchiveCandidate(
            url=url,
            title="688012 年度公告",
            published_at=published_dt,
            publisher_document_id="1225122999",
            listing_url="https://www.cninfo.com.cn/new/disclosure",
            listing_hash="a" * 64,
            immutable_attachment=True,
            security_code="688012",
        )
        first = collector.archive(
            candidate,
            dimension="15_events",
            cutoff_at=cutoff_nov9,
            symbol="688012.SH",
            subject="中微公司",
        )
        assert len(http.calls) == 1
        assert first.content_hash

        # Same URL on next trading day (cutoff_nov10 >= publisher_published_at) MUST reuse with ZERO HTTP calls!
        second = collector.archive(
            candidate,
            dimension="15_events",
            cutoff_at=cutoff_nov10,
            symbol="688012.SH",
            subject="中微公司",
        )
        assert len(http.calls) == 1
        assert second.content_hash == first.content_hash
        assert second.metadata.get("pre_download_reused") is True

        # Cutoff earlier than publisher_published_at MUST NOT reuse cached entry (cannot bypass cutoff_at)
        try:
            collector.archive(
                candidate,
                dimension="15_events",
                cutoff_at=cutoff_before,
                symbol="688012.SH",
                subject="中微公司",
            )
            raise AssertionError("expected archive_after_cutoff")
        except Exception as exc:
            assert "after_cutoff" in getattr(exc, "code", str(exc))
            assert len(http.calls) == 2

    # observed_upper_bound documents MUST NEVER be indexed or reused!
    upper_url = "https://www.cninfo.com.cn/finalpage/2026-10-15/9999999999.PDF"
    upper_http = _FakeHttp(pdf_raw)
    with patch(
        "research_system.market_data.research_archive.extract_pdf_text",
        return_value=(long_text, {"extractor": "pypdf", "page_count": 1, "pages_processed": 1, "pages_without_text": []}),
    ):
        upper_collector = ResearchArchiveCollector(
            store=store,
            http=upper_http,
            clock=lambda: datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc),
        )
        upper_cand = ArchiveCandidate(
            url=upper_url,
            title="688012 未标注发布时间公告",
            published_at=None,
            publisher_document_id="9999999999",
            security_code="688012",
        )
        upper_collector.archive(
            upper_cand,
            dimension="15_events",
            cutoff_at=cutoff_nov9,
            symbol="688012.SH",
            subject="中微公司",
        )
        assert store.lookup_immutable_url(upper_url) is None

        # Even if a poison entry with publication_time_basis='observed_upper_bound' is injected on disk, lookup refuses it!
        store._url_index_path(upper_url).parent.mkdir(parents=True, exist_ok=True)
        store._url_index_path(upper_url).write_text(
            '{"publication_time_basis": "observed_upper_bound", "publisher_published_at": "2026-10-15T00:00:00+00:00", "version_proven": true}',
            encoding="utf-8",
        )
        assert store.lookup_immutable_url(upper_url) is None
        upper_collector.archive(
            upper_cand,
            dimension="15_events",
            cutoff_at=cutoff_nov10,
            symbol="688012.SH",
            subject="中微公司",
        )
        assert len(upper_http.calls) == 2
