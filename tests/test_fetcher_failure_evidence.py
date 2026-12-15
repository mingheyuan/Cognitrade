from __future__ import annotations

from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.fetch import (
    build_fetcher_failure,
    build_scoped_capital_snapshot,
    build_timeout_snapshot,
)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RuntimeError("no data"), "no_data"),
        (ValueError("parse failed"), "parse_failed"),
        (ConnectionError("429"), "rate_limited"),
    ],
)
@pytest.mark.parametrize("root", [False, True])
def test_fetcher_error_retains_category_without_transport_details(
    error: Exception, status: str, root: bool
) -> None:
    result: dict[str, Any] = build_fetcher_failure(
        query="fixture",
        symbol="600519.SH",
        snapshot_type="market",
        exc=error,
        symbol_route_failed=root,
    )
    assert result["source_trace"][0]["status"] == status
    assert result["source_trace"][0]["error_type"] == type(error).__name__
    assert result["degrade_reason"] == f"{type(error).__name__}: {status}"
    assert result["facts"]["_uzi_raw_result"]["error"] == result["degrade_reason"]
    assert ("_uzi_symbol_route_failed" in result["facts"]) is root
    assert ("_uzi_fetcher_id" in result["facts"]) is not root
    assert "wave_timing" not in result


@pytest.mark.parametrize("reason", [None, "window closed"])
def test_timeout_keeps_wave_budget_and_invocation_reason(reason: str | None) -> None:
    result: dict[str, Any] = build_timeout_snapshot(
        query="fixture",
        symbol="600519.SH",
        snapshot_type="policy",
        timeout_seconds=2.5,
        reason=reason,
    )
    assert result["wave_timing"]["dimension"] == "13_policy"
    assert result["wave_timing"]["wave_timeout_seconds"] == 2.5
    assert result["degrade_reason"] == (reason or "fetcher timeout > 2.5s")
    assert result["facts"]["_uzi_raw_result"]["_timeout"] is True
    assert result["source_trace"][0]["error_type"] == "fetcher_wave_timeout"


def test_scoped_recovery_records_a_skipped_universe_scan() -> None:
    result: dict[str, Any] = build_scoped_capital_snapshot(
        query="fixture", symbol="600519.SH"
    )
    assert result["source"]["source_id"] == "scoped_recovery"
    assert result["source_trace"][0]["source_id"] == "uzi_3_9_2"
    assert result["source_trace"][0]["status"] == "skipped"
    assert result["source_trace"][0]["error_type"] == "ScopedRecovery"
    assert "wave_timing" not in result
