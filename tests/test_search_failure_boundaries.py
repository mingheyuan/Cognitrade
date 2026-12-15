"""Only fake transports and temporary on-disk search entries are used here."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from research_system.adapters.vendors import unified_web_search as search
from research_system.adapters.vendors import uzi_search_cache as cache
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter


@pytest.mark.parametrize(
    ("code", "status"), [(403, "blocked"), (429, "rate_limited"), (503, "error")]
)
def test_http_status_survives_without_caching_failures(
    code: int, status: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    response = Mock(status_code=code)
    response.raise_for_status.side_effect = requests.HTTPError(
        "private upstream", response=response
    )
    with (
        patch.object(
            search,
            "configured_compliant_providers",
            return_value=[("tavily", "fake-key")],
        ),
        patch.object(requests, "post", return_value=response) as post,
    ):
        for _ in range(2):
            result = search.unified_search(
                f"offline-{code}", cache_dir=tmp_path, allow_ddgs_fallback=False
            )
            assert result["status"] == status
            assert result["attempts"] == [
                {
                    "provider": "tavily",
                    "status": status,
                    "error_type": "RuntimeError" if code == 429 else "HTTPError",
                }
            ]
    assert post.call_count == 2
    assert list(tmp_path.iterdir()) == []
    assert "private upstream" not in caplog.text
    assert "fake-key" not in caplog.text


def test_corrupt_cache_and_unwritable_disk_keep_fresh_results(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    response = Mock(status_code=200)
    response.json.return_value = {
        "results": [
            {"title": "title", "content": "body", "url": "https://example.invalid"}
        ]
    }
    with (
        patch.object(search, "_MEM_CACHE", {}),
        patch.object(
            search, "configured_compliant_providers", return_value=[("tavily", "test")]
        ),
        patch.object(requests, "post", return_value=response) as post,
    ):
        first = search.unified_search(
            "local", cache_dir=tmp_path, allow_ddgs_fallback=False
        )
        (tmp_path / f"{first['cache_key']}.json").write_text("{", encoding="utf-8")
        with (
            patch.object(search, "_MEM_CACHE", {}),
            patch.object(Path, "write_text", side_effect=OSError("private upstream")),
        ):
            second = search.unified_search(
                "local", cache_dir=tmp_path, allow_ddgs_fallback=False
            )
            third = search.unified_search(
                "local", cache_dir=tmp_path, allow_ddgs_fallback=False
            )
    assert second == first
    assert third["from_cache"] is True
    assert post.call_count == 2
    assert "search.cache read failed" in caplog.text
    assert "search.cache write failed" in caplog.text
    assert "private upstream" not in caplog.text


def test_readonly_module_does_not_prevent_later_import_rebinding(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def original(query: str) -> str:
        return query

    class ReadOnly:
        @property
        def search(self) -> Callable[[str], str]:
            return original

    library = SimpleNamespace(search=original)
    consumer = SimpleNamespace(web_search=original)
    registry = SimpleNamespace(modules={"readonly": ReadOnly(), "consumer": consumer})
    with (
        patch.object(cache, "sys", registry),
        patch.object(importlib, "import_module", return_value=library),
    ):
        cache.install_native_search_cache_identity()
    assert consumer.web_search is library.search
    assert consumer.web_search is not original
    assert "search.cache rebind failed attr=search type=AttributeError" in caplog.text


def test_engine_error_is_delivered_by_the_worker_and_not_cached(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class EngineError(Exception):
        pass

    error = EngineError("private upstream")
    sdk = MagicMock()
    sdk.DDGS.return_value.__enter__.return_value.text.side_effect = error
    with (
        patch.dict(sys.modules, {"ddgs": sdk}),
        patch.object(search, "configured_compliant_providers", return_value=[]),
    ):
        result = search.unified_search("fake-query")
        with pytest.raises(EngineError) as caught:
            UziWebSearchAdapter().search(query="fake-query", dimension="policy")
    assert caught.value is error
    assert result["status"] == "error"
    assert "search.ddgs failed type=EngineError count=" in caplog.text
    assert "search.worker failed type=EngineError count=" in caplog.text
    assert "private upstream" not in caplog.text
    assert "fake-query" not in caplog.text
