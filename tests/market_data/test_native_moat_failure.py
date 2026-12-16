"""Failure reporting across the native moat process boundary."""

from collections.abc import Callable
from time import monotonic

import pytest

from research_system.market_data import native_moat


@pytest.mark.parametrize(
    ("queries", "error"),
    [([], "ValueError"), ([{"key": "incomplete"}], "KeyError")],
)
def test_worker_reports_one_redacted_failure(
    queries: list[dict[str, str]], error: str, capfd: pytest.CaptureFixture[str],
) -> None:
    replay: Callable[..., dict[str, object]] = native_moat.replay_moat
    result = replay(
        {"symbol": "600519.SH", "basic": {"name": "private-fixture"}, "queries": queries},
        deadline_at=monotonic() + 30,
    )

    assert result == {"status": "failed", "error_type": error, "isolation_events": []}
    stderr = capfd.readouterr().err
    assert stderr.count("moat.worker failed") == 1
    assert f"moat.worker failed type={error} count=1 " in stderr
    assert "_native_worker:" in stderr
    assert "private-fixture" not in stderr
    assert "600519.SH" not in stderr
    assert "native_moat_query_recording_incomplete" not in stderr
