from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.fetch import (
    build_fetch_options,
    parse_fetcher_snapshot,
)
from research_system.runtime.platform.settings import Settings


@pytest.mark.parametrize(
    ("profile", "count"), [(None, 20), ("lite", 5), ("medium", 20), (" DEEP ", 100)]
)
def test_fund_holder_request_follows_profile(
    tmp_path: Path, profile: str | None, count: int
) -> None:
    options = build_fetch_options(
        "6_fund_holders", Settings.from_env(tmp_path), profile
    )
    assert options == {"fund_stats_top_n": count}


@pytest.mark.parametrize(
    ("enabled", "listed", "cookie", "expected"),
    [
        (True, True, "fixture", True),
        (False, True, "fixture", False),
        (True, False, "fixture", False),
        (True, True, None, False),
    ],
)
def test_contest_options_require_all_three_settings(
    tmp_path: Path, enabled: bool, listed: bool, cookie: str | None, expected: bool
) -> None:
    settings = Settings.from_env(tmp_path).model_copy(
        update={
            "sensitive_sources_enabled": enabled,
            "sensitive_source_allowlist": [" XUEQIU "] if listed else [],
            "xueqiu_cookie": cookie,
        }
    )
    assert build_fetch_options("19_contests", settings, None) == {
        "cognitrade_xueqiu_policy": {
            "enabled": expected,
            "cookie": cookie if expected else None,
        },
    }


@pytest.mark.parametrize(
    ("kind", "data", "expected"),
    [
        ("kline", {"ohlcv": [{"close": 12}] * 259}, True),
        ("kline", {"ohlcv": [{"close": 12}] * 260}, False),
        ("market", {"price": 7}, False),
        ("market", {}, True),
        ("valuation", {"pe_ttm": 7}, False),
        ("valuation", {"pb": 0}, True),
        ("governance", {"pledge": []}, True),
        ("governance", {"pledge": [], "source_coverage": {}}, False),
        ("capital_flow", {}, False),
        ("capital_flow", {"main_fund_flow_20d": []}, True),
        ("lhb", {"lhb_count_30d": 0, "lhb_records": []}, True),
        ("lhb", {"lhb_count_30d": 0, "lhb_records": [{"seat": "A"}]}, False),
    ],
)
def test_recovery_keeps_the_requested_entity(
    kind: str, data: dict[str, Any], expected: bool
) -> None:
    raw = {"ticker": "600519", "data": data, "_source": {"provider_id": "direct"}}
    result = parse_fetcher_snapshot(
        query="test", symbol="600519.SH", industry=None, snapshot_type=kind, result=raw
    )
    assert result.needs_recovery is expected
    assert result.target_symbol == "600519.SH"
    facts = result.snapshot["facts"]
    assert isinstance(facts, dict)
    assert facts["_uzi_raw_result"] is raw


def test_single_fetcher_retains_provider_failure_and_industry() -> None:
    raw = {
        "ticker": "600519",
        "data": {},
        "error": "transport: fixture",
        "_source_trace": [{"source_id": "demo"}],
    }
    result = parse_fetcher_snapshot(
        query="query", symbol=None, industry="酒类", snapshot_type="policy", result=raw
    )
    assert result.target_symbol == "600519"
    assert result.snapshot["sector"] == "酒类"
    assert result.snapshot["quality_status"] == "data_gap"
    trace = result.snapshot["source_trace"]
    assert isinstance(trace, list)
    assert trace[0] == {"source_id": "demo"}
    assert trace[-1]["error_type"] == "transport"
