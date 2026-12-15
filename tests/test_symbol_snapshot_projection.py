from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.fetch import (
    project_uzi_symbol_snapshot,
)


def _project(kind: str, symbol: dict[str, Any]) -> dict[str, Any]:
    before = deepcopy(symbol)
    projected = project_uzi_symbol_snapshot(
        query="fixture",
        requested_symbol="600519.SH",
        snapshot_type=kind,
        symbol_result=symbol,
    )
    assert before == symbol
    return projected


@pytest.mark.parametrize(
    ("fields", "present", "value"),
    [
        ({}, False, None),
        ({"fund_managers": None}, True, None),
        ({"fund_managers": []}, True, []),
    ],
)
def test_bonus_presence_and_value_are_preserved(
    fields: dict[str, Any], present: bool, value: object
) -> None:
    result = _project("fund_holders", fields)
    assert result["facts"]["_uzi_top_level_fields"]["fund_managers"] == {
        "present": present,
        "value": value,
    }
    assert ("fund_managers" in result["facts"]) is present
    assert "_uzi_raw_result" not in result["facts"]


def test_bonus_diagnostic_is_separate_from_root_value() -> None:
    raw = {"data": {}, "source": "bonus", "_timeout": True}
    result = _project(
        "similar_stocks",
        {
            "similar_stocks": [],
            "_uzi_bonus_results": {"similar_stocks": raw},
            "dimensions": {"similar_stocks": {"data": {"unused": 1}}},
        },
    )
    assert result["facts"]["_uzi_raw_result"] is raw
    assert result["facts"]["similar_stocks"] == []
    assert result["quality_status"] == "data_gap"
    assert result["degrade_reason"] == "fetcher timed out"


def test_symbol_identity_provenance_and_pipeline_error() -> None:
    raw = {
        "data": {"name": "sample", "price": 3},
        "source": "upstream",
        "_source": {"provider_id": "direct"},
        "_source_trace": [{"provider_id": "first"}],
        "_pipeline": {"quality": "error", "error": "parse: failed", "cached": True},
    }
    execution = {
        "lane": "pipeline",
        "fallback_reason": "preflight",
        "search_budget": {"used": 1},
    }
    result = _project(
        "market",
        {
            "ticker": "600519",
            "dimensions": {"0_basic": raw},
            "_uzi_execution": execution,
        },
    )
    assert result["symbol"] == "600519.SH"
    assert result["facts"]["_uzi_execution"] == execution
    assert result["facts"]["_uzi_root_fields"]["ticker"] == {
        "present": True,
        "value": "600519",
    }
    assert result["source"]["from_cache"] is True
    assert result["fallback_applied"] is True
    assert result["source_trace"] == result["facts"]["_uzi_source_trace"]
    assert result["source_trace"][-1]["error_type"] == "parse"
    assert result["facts"]["market_overview"]["latest_bar"]["close"] == 3
    assert result["facts"]["_uzi_raw_result"] is raw
