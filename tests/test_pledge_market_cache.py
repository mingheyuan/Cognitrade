"""Exercise the date cache with a temporary directory, never the runtime workspace."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.tushare.pledge import PledgeResult, fetch_pledge_day

DAY = "20200101"


def test_only_completed_pages_are_shared(tmp_path: Path) -> None:
    query = Mock(side_effect=[([{"row": 1}], "failed"), ([], "success")])
    assert fetch_pledge_day(tmp_path, "official", DAY, query) == ([{"row": 1}], "failed")
    assert not list(tmp_path.glob("*.json"))
    assert fetch_pledge_day(tmp_path, "official", DAY, query) == ([], "success")
    assert fetch_pledge_day(tmp_path, "official", DAY, query) == ([], "success")
    assert query.call_count == 2
    other = Mock(return_value=([{"row": 2}], "success"))
    assert fetch_pledge_day(tmp_path, "proxy", DAY, other) == ([{"row": 2}], "success")
    assert len(list(tmp_path.glob("*.json"))) == 2


@pytest.mark.parametrize("corrupt", ["incomplete", '{"rows":[],"ts":"bad"}', '{"ts":0,"rows":null}'])
def test_malformed_cache_never_proves_zero(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, corrupt: str
) -> None:
    (tmp_path / f"pledge_stat_official_{DAY}.json").write_text(corrupt, encoding="utf-8")
    result = fetch_pledge_day(tmp_path, "official", DAY, lambda: ([], "failed"))
    assert result == ([], "failed")
    assert "pledge.cache" in caplog.text


def test_expiry_at_legacy_deadline(tmp_path: Path) -> None:
    path = tmp_path / f"pledge_stat_official_{DAY}.json"
    path.write_text(json.dumps({"ts": 100, "rows": []}), encoding="utf-8")
    fetch = Mock(return_value=([{"changed": True}], "success"))
    # Mock only the cache clock; date.today() must still place DAY in the past.
    with patch("research_system.adapters.tushare.row_cache.time") as clock:
        clock.time.return_value = 100 + 7 * 86400 - 1
        assert fetch_pledge_day(tmp_path, "official", DAY, fetch) == ([], "success")
    fetch.assert_not_called()
    with patch("research_system.adapters.tushare.row_cache.time") as clock:
        clock.time.return_value = 100 + 7 * 86400
        assert fetch_pledge_day(tmp_path, "official", DAY, fetch) == ([{"changed": True}], "success")
    fetch.assert_called_once_with()


def test_publication_error_keeps_source_observation(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with patch("research_system.adapters.tushare.row_cache.os.replace", side_effect=OSError("private-path")):
        result = fetch_pledge_day(tmp_path, "proxy", DAY, lambda: ([{"active": True}], "success"))
    assert result == ([{"active": True}], "success")
    assert "pledge.cache publish failed type=OSError" in caplog.text
    assert "private-path" not in caplog.text
    assert not list(tmp_path.glob("*.json"))


def test_unlock_and_close_errors_do_not_replace_source_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    original = TimeoutError("SDK timeout")
    file = Mock()
    file.close.side_effect = OSError("close")
    with (
        patch.object(Path, "open", return_value=file),
        patch("research_system.adapters.tushare.row_cache.fcntl.flock", side_effect=[None, OSError("unlock")]),
        pytest.raises(TimeoutError) as caught,
    ):
        fetch_pledge_day(tmp_path, "proxy", DAY, Mock(side_effect=original))
    assert caught.value is original
    assert "pledge.cache unlock failed" in caplog.text
    assert "pledge.cache close failed" in caplog.text
    file.close.assert_called_once_with()


def test_concurrent_symbols_share_a_date_without_repeating_fetch(tmp_path: Path) -> None:
    start = Barrier(4, timeout=5)
    query = Mock(return_value=([{"active": True}], "success"))

    def load() -> PledgeResult:
        start.wait()
        return fetch_pledge_day(tmp_path, "proxy", DAY, query)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(load) for _ in range(4)]
        rows = [f.result(timeout=5) for f in futures]
    assert rows == [([{"active": True}], "success")] * 4
    query.assert_called_once_with()
