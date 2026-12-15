"""No-network cache and disclosure evidence checks."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.vendors import chairman_disclosures as chairman
from research_system.adapters.vendors import cninfo_annual_report as annual
from research_system.adapters.vendors.disclosure_cache import (
    disclosure_cache_directory,
    publish_disclosure,
)

URL = "https://static.cninfo.com.cn/finalpage/2026-04-18/123456.PDF"


def test_failed_cache_replace_preserves_previous_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "payload.json"
    publish_disclosure(path, {"pages": ["上一份"]})
    original = path.read_bytes()
    with patch(
        "research_system.adapters.vendors.disclosure_cache.os.replace", side_effect=OSError("private-path")
    ):
        publish_disclosure(path, {"pages": ["更新"]})
    assert path.read_bytes() == original
    assert "cninfo.cache publish failed type=OSError" in caplog.text
    assert "private-path" not in caplog.text


def test_cache_directory_failure_is_visible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from research_system.runtime.platform.settings import Settings

    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with patch.object(Settings, "from_env", return_value=Mock(workspace_root=blocked)):
        assert disclosure_cache_directory("cninfo_annual_reports") is None
    assert "cninfo.cache setup failed" in caplog.text


def test_chairman_document_checks_issuer_before_using_cache(tmp_path: Path) -> None:
    path = tmp_path / (hashlib.sha256(URL.encode()).hexdigest()[:24] + ".json")
    row = {"url": URL, "issuer": "测试发行人"}
    saved = {"url": URL, "pages": ["测试发行人 任职公告"], "sha256": "test"}
    publish_disclosure(path, saved)
    with (
        patch.object(chairman, "disclosure_cache_directory", return_value=tmp_path),
        patch("requests.get", side_effect=TimeoutError("offline")) as get,
    ):
        assert chairman.read_document(row, deadline=monotonic() + 10) == {**row, **saved}
        get.assert_not_called()
        with pytest.raises(TimeoutError):
            chairman.read_document({**row, "issuer": "其他发行人"}, deadline=monotonic() + 10)
        get.assert_called_once()


def test_unreadable_issuer_index_does_not_overwrite_source_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "szse_stock_list.json"
    path.write_text("broken", encoding="utf-8")
    session = Mock()
    session.get.return_value.json.return_value = {
        "stockList": [{"code": "000001", "orgId": "mock", "zwjc": "测试"}]
    }
    session.post.return_value.json.return_value = {"announcements": [], "totalAnnouncement": 0}
    session.post.return_value.content = b"[]"
    with (
        patch.object(chairman, "disclosure_cache_directory", return_value=tmp_path),
        patch("requests.Session", return_value=session),
    ):
        catalog = chairman.get_catalog("000001.SZ", date(2026, 5, 1), deadline=monotonic() + 10)
    assert catalog["count"] == 0
    assert path.read_text(encoding="utf-8") == "broken"
    assert "cninfo.stock_list cache read failed" in caplog.text


def test_annual_report_uses_versioned_cache_before_pdf_request(tmp_path: Path) -> None:
    doc = {"url": URL, "parser_version": 2, "core_competitiveness": {"found": False}}
    cache = tmp_path / (hashlib.sha256(URL.encode()).hexdigest()[:24] + ".json")
    publish_disclosure(cache, doc)
    session = Mock()
    session.post.return_value.json.return_value = {
        "announcements": [
            {
                "secCode": "000001",
                "announcementTitle": "2025年年度报告",
                "announcementTime": 1776470400000,
                "adjunctUrl": "finalpage/2026-04-18/123456.PDF",
            }
        ]
    }
    with (
        patch.object(annual, "disclosure_cache_directory", return_value=tmp_path),
        patch.object(annual, "AkShareEventsAdapter"),
        patch("requests.Session", return_value=session),
        patch.object(annual, "_REPORT_CACHE", {}),
    ):
        assert annual.fetch_latest_annual_report("000001.SZ", as_of_date=date(2026, 5, 1)) == doc
    session.get.assert_not_called()
    session.close.assert_called_once()
    assert json.loads(cache.read_text(encoding="utf-8")) == doc


def test_failed_document_collection_keeps_previous_facts_and_redacts_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    trace: list[dict[str, object]] = []
    facts = {"prior": 42}
    sources = {"prior": "earlier"}
    with patch.object(chairman, "get_catalog", side_effect=RuntimeError("credential")):
        returned = chairman.complete_cninfo(
            facts, sources, ticker="000001.SZ", target=date(2026, 5, 1), trace=trace
        )
    assert returned == (facts, sources, False)
    assert trace[0]["status"] == "provider_unavailable"
    assert trace[0]["error_type"] == "RuntimeError"
    assert "cninfo.chairman failed type=RuntimeError count=" in caplog.text
    assert "credential" not in caplog.text
