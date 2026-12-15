"""Local checks for SDK retry timing and scalar conversions."""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, call, patch

import numpy as np
import pytest

from research_system.adapters.akshare import client
from research_system.adapters.akshare.mapping import coerce_numeric, normalize_value
from research_system.adapters.vendors import akshare_utils


def test_exhaustion_logs_each_attempt_and_raises_last_error(caplog: pytest.LogCaptureFixture) -> None:
    last = ValueError("private-query")
    fetch = Mock(side_effect=[ConnectionError(), TimeoutError(), last])
    wait = Mock()
    with pytest.raises(ValueError) as caught:
        client.fetch_with_retry(fetch, attempts=3, delay_seconds=0.25, wait=wait)
    assert caught.value is last
    assert wait.call_args_list == [call(0.25), call(0.5)]
    assert fetch.call_count == 3
    assert "private-query" not in caplog.text
    assert caplog.text.count("akshare.fetch failed type=") == 3


def test_public_entry_stops_at_first_response_including_empty_data() -> None:
    fetch = Mock(side_effect=[TimeoutError(), [], [1]])
    with patch.object(akshare_utils, "sleep") as wait:
        assert akshare_utils.call_with_retry(fetch) == []
    assert fetch.call_count == 2
    wait.assert_called_once_with(1.0)


def test_optional_javascript_runtime_has_one_visible_initialization_attempt(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(client, "_AKSHARE_JS_RUNTIME_READY", False)
    with patch.object(client, "import_module", side_effect=ImportError("optional")) as load:
        akshare_utils.initialize_akshare_js_runtime()
        client.initialize_akshare_js_runtime()
    load.assert_called_once_with("py_mini_racer")
    assert "akshare.js initialization unavailable type=ImportError" in caplog.text


def test_non_scalar_column_preserves_display_text_and_reports_failure(caplog: pytest.LogCaptureFixture) -> None:
    column = np.array([1, 2])
    assert normalize_value(column) == str(column)
    assert "akshare.cell retained as text type=ValueError" in caplog.text
    assert normalize_value(np.float64("nan")) is None
    assert normalize_value(date(2026, 12, 1)) == "2026-12-01"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (np.int64(0), 0.0),
        (np.bool_(False), None),
        ("(1,275.5万)", -12755000.0),
        ("0.025亿%", 25000.0),
        ("1.2万亿", 1200000000000.0),
        # Keep the original binary division result, including its last bit.
        ("12.3%", 12.3 / 100.0),
        ("--", None),
    ],
)
def test_provider_amount_notation(raw: object, expected: float | None) -> None:
    assert coerce_numeric(raw) == expected
