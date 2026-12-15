"""Evidence collection without actual browsers, credentials or network traffic."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from research_system.adapters.vendors.uzi_browser_adapter import UziBrowserAdapter
from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.runtime.platform.settings import Settings


def browser() -> UziBrowserAdapter:
    settings = Mock(
        spec=Settings,
        browser_sources_enabled=True,
        sensitive_sources_enabled=True,
        sensitive_source_allowlist={"iwencai", "ths_f10"},
    )
    return UziBrowserAdapter(settings)


def test_optional_selector_keeps_available_html_and_closes_browser(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch("playwright.sync_api.sync_playwright") as runtime:
        chromium = runtime.return_value.__enter__.return_value.chromium
        handle = chromium.launch.return_value
        page = handle.new_context.return_value.new_page.return_value
        page.wait_for_selector.side_effect = PlaywrightTimeout("private upstream")
        page.content.return_value = "<body>recorded</body>"
        result = browser().fetch_native_html(
            source_id="iwencai",
            url="https://www.iwencai.com/unifiedwap/result",
            timeout_seconds=5,
            wait_for=".optional",
        )
    assert result == "<body>recorded</body>"
    handle.close.assert_called_once_with()
    assert "browser.selector" in caplog.text
    assert "private upstream" not in caplog.text


def test_browser_tasks_keep_independent_strategy_results(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = browser()
    with patch.object(
        adapter,
        "_collect",
        side_effect=[
            PlaywrightTimeout("private upstream"),
            {"text_excerpt": "recorded"},
        ],
    ):
        result = adapter.collect_many(
            source_ids=("iwencai", "ths_f10"), symbol="000001", query="private query"
        )
    assert list(result["evidence"]) == ["ths_f10"]
    assert [item["status"] for item in result["source_trace"]] == [
        "provider_unavailable",
        "available",
    ]
    assert "browser.page failed type=TimeoutError count=" in caplog.text
    assert "private upstream" not in caplog.text
    assert "private query" not in caplog.text


def test_disabled_browser_does_not_attempt_a_request() -> None:
    adapter = UziBrowserAdapter(Mock(spec=Settings, browser_sources_enabled=False))
    with (
        patch("playwright.sync_api.sync_playwright") as runtime,
        pytest.raises(PermissionError, match="browser_sources_disabled"),
    ):
        adapter.fetch_native_html(
            source_id="iwencai", url="https://www.iwencai.com/", timeout_seconds=1
        )
    runtime.assert_not_called()


def test_no_mentions_is_different_from_one_failed_source() -> None:
    adapter = UziHotTrendAdapter()
    with patch.object(
        adapter, "_request_json", side_effect=[TimeoutError(), {}, {}, {}, {}, {}]
    ) as load:
        result = adapter.get_mentions(name="fixture")
    assert load.call_count == 6
    assert result["platforms_ok"] == 5
    assert result["total_hits"] == 0
    assert result["source_trace"][0] == {
        "source_id": "weibo",
        "status": "provider_unavailable",
        "error_type": "TimeoutError",
    }


def test_unavailable_news_sources_cannot_be_reported_as_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = UziNewsAdapter()
    with (
        patch.object(
            adapter, "_get", side_effect=ConnectionError("private upstream")
        ) as get,
        pytest.raises(ValueError, match="no direct news data"),
    ):
        adapter.get_news(symbol="000001")
    assert get.call_count > 1
    assert "private upstream" not in caplog.text
    assert "provider.direct_news failed" in caplog.text
