"""The market-wide query must not turn truncation or failure into a cached empty day."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.tushare.lhb import fetch_cached_lhb_rows, fetch_lhb_rows


def test_empty_success_is_reused_but_failed_attempts_are_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    q = Mock()
    q.rows.side_effect = [TimeoutError("private-data"), TushareClientError("not available"), []]
    with patch("research_system.adapters.tushare.lhb.time.sleep") as wait:
        responses = [
            fetch_cached_lhb_rows(tmp_path, q, "top_list_20261202", 7200, "top_list", trade_date="20261202")
            for _ in range(3)
        ]
    assert responses == [([], False), ([], True), ([], True)]
    assert q.rows.call_count == 3
    wait.assert_called_once_with(0.4)
    assert caplog.text.count("lhb.query failed") == 2
    assert "private-data" not in caplog.text


@pytest.mark.parametrize("count", [9999, 10000, 10001])
def test_response_limit_is_exclusive(tmp_path: Path, count: int) -> None:
    q = Mock()
    rows = [{"code": "test"}] * count
    q.rows.return_value = rows
    result = fetch_cached_lhb_rows(tmp_path, q, "top_list_20261202", 7200, "top_list", trade_date="20261202")
    assert result == (rows, True)
    assert (tmp_path / "top_list_20261202.json").exists() == (count < 10000)


def test_direct_query_does_not_retry_by_default() -> None:
    q = Mock()
    q.rows.side_effect = TimeoutError()
    with patch("research_system.adapters.tushare.lhb.time.sleep") as wait:
        assert fetch_lhb_rows(q, "top_inst", ts_code="000001.SZ", trade_date="20261202") == ([], False)
    wait.assert_not_called()
    q.rows.assert_called_once_with("top_inst", ts_code="000001.SZ", trade_date="20261202")


def test_optional_cache_path_can_become_unavailable() -> None:
    q = Mock()
    q.rows.side_effect = [PermissionError("denied"), [{"is_open": 1}]]
    with patch("research_system.adapters.tushare.lhb.time.sleep") as wait:
        assert fetch_cached_lhb_rows(None, q, "cal", 86400, "trade_cal") == ([{"is_open": 1}], True)
    wait.assert_called_once_with(0.4)
