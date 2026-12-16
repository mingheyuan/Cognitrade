from __future__ import annotations

from copy import deepcopy
from typing import cast

import pytest

from domain_packs.finance_ashare.subagents import uzi_bonus_inputs
from research_system.runtime.domain_packs.providers import BonusInputs

provider: BonusInputs = uzi_bonus_inputs


def bonus_row(
    identifier: str, kind: str, facts: dict[str, object]
) -> dict[str, object]:
    return {
        "snapshot_type": kind,
        "snapshot_id": identifier,
        "facts": {"_uzi_bonus_projection": "uzi-dim-result-v8", **facts},
    }


def test_proven_null_differs_from_an_absent_owner_value() -> None:
    owner = bonus_row(
        "s1", "fund_holders", {"_uzi_raw_result": {"data": {"fund_managers": None}}}
    )
    selected = provider.select_bonus_inputs([owner])
    assert selected["fund_managers"] == {
        "present": True,
        "value": None,
        "reason": "selected_owner_data",
        "snapshot_ids": ["s1"],
    }
    assert selected["similar_stocks"] == {
        "present": False,
        "reason": "not_observed",
        "snapshot_ids": [],
    }


def test_conflicting_ownership_keeps_only_evidence_ids() -> None:
    rows = [
        bonus_row(
            str(i),
            "similar_stocks",
            {"_uzi_raw_result": {"data": {"similar_stocks": value}}},
        )
        for i, value in enumerate([None, [], [{"code": "600001"}]])
    ]
    assert provider.select_bonus_inputs(rows)["similar_stocks"] == {
        "present": False,
        "reason": "conflicting_owner_observations",
        "snapshot_ids": ["0", "1", "2"],
    }


def test_selected_pipeline_values_do_not_alias_frozen_records() -> None:
    envelope = {
        "_pipeline": {"dim_key": "6_fund_holders"},
        "data": {"fund_managers": [{"id": "A"}]},
    }
    owner = bonus_row(
        "owner",
        "fund_holders",
        {
            "_uzi_top_level_fields": {
                "fund_managers": {"present": True, "value": envelope}
            }
        },
    )
    original = deepcopy(owner)
    selection = provider.select_bonus_inputs([owner])["fund_managers"]
    assert selection["reason"] == "native_bonus_from_retained_pipeline_envelope"
    assert selection["value"] == [{"id": "A"}]
    cast(list[dict[str, str]], selection["value"])[0]["id"] = "B"
    assert owner == original


@pytest.mark.parametrize("cause", ["_timeout", "error"])
def test_unobservable_owner_blocks_mirror_reuse(cause: str) -> None:
    mirror = bonus_row(
        "old",
        "market",
        {"_uzi_top_level_fields": {"fund_managers": {"present": True, "value": []}}},
    )
    failed = bonus_row(
        "current", "fund_holders", {"_uzi_raw_result": {cause: "failure"}}
    )
    decision = provider.select_bonus_inputs([mirror, failed])["fund_managers"]
    assert decision == {
        "present": False,
        "reason": "owner_failed_without_bonus_observation",
        "snapshot_ids": ["current"],
    }
