from __future__ import annotations

from collections.abc import Mapping
from typing import cast

import pytest

from domain_packs.finance_ashare.subagents.uzi_392_native_commands import (
    execute_panel_only,
    execute_scan_trap,
    execute_segmental_model,
)


def snapshot(kind: str, data: Mapping[str, object]) -> dict[str, object]:
    return {
        "snapshot_type": kind,
        "symbol": "600000",
        "facts": {"_uzi_raw_result": {"data": dict(data)}},
    }


def test_mixed_targets_keep_results_but_deduplicate_gaps() -> None:
    rows = [
        snapshot(
            "trap", {"snippets": {"press": [{"body": "news"}]}, "trap_level": "🟡 注意"}
        )
    ]
    out = execute_scan_trap(
        rows, ["600000", "000001", "000001"], query="朋友推荐，直播间跟单"
    )
    assert out["quality_status"] == "degraded"
    assert out["data_gap"] == ["000001:dimension_missing:18_trap"]
    results = cast(list[dict[str, object]], out["results"])
    assert [r["symbol"] for r in results] == ["600000", "000001", "000001"]
    result = cast(dict[str, object], results[0]["result"])
    assert result["promotion_context"] == ["朋友推荐", "直播间", "跟单"]
    assert result["base_result"] == {
        "snippets": {"press": [{"body": "news"}]},
        "trap_level": "🟡 注意",
    }
    command = cast(dict[str, object], result["command_result"])
    assert command["trap_level"] == "🟠 警惕"


@pytest.mark.parametrize(
    "snippets", [None, {}, {"source": [{"title": "  ", "body": None}]}]
)
def test_trap_requires_text_or_a_link(snippets: object) -> None:
    rows = [snapshot("trap", {"snippets": snippets})]
    out = execute_scan_trap(rows, ["600000"], query="检查")
    assert out["data_gap"] == ["600000:trap_search_evidence_missing"]
    assert out["quality_status"] == "data_gap"


def test_command_requirements_and_empty_selection() -> None:
    rows = [snapshot("market", {"price": 12})]
    panel = execute_panel_only(rows, ["600000"])
    assert panel["data_gap"] == ["600000:dimension_missing:1_financials"]
    segment = execute_segmental_model(rows, ["600000"])
    assert segment["data_gap"] == [
        "600000:dimension_missing:1_financials",
        "600000:dimension_missing:5_chain",
    ]
    assert segment["phase"] == "awaiting_assumptions"
    assert execute_panel_only([], [])["data_gap"] == ["target_missing"]
