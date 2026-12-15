"""The probe must observe the same analysis code and owner evidence as reports."""

from domain_packs.finance_ashare.subagents import (
    uzi_392_analysis,
    uzi_392_native_methods,
    uzi_bonus_inputs,
)
from research_system.runtime import finance


def test_analysis_and_projection_resolve_the_original_modules() -> None:
    assert finance.analysis is uzi_392_analysis
    assert finance.native_methods is uzi_392_native_methods
    assert finance.analysis.build_uzi_raw is finance.native_methods.build_uzi_raw
    assert finance.analysis.prepare_native_computation is uzi_392_analysis.prepare_native_computation


def test_a_recorded_empty_owner_is_different_from_no_observation() -> None:
    assert finance.bonus_inputs is uzi_bonus_inputs
    observation: dict[str, object] = {
        "snapshot_id": "holding",
        "snapshot_type": "fund_holders",
        "facts": {"_uzi_raw_result": {"data": {"fund_managers": []}}},
    }
    selected = finance.bonus_inputs.select_bonus_inputs([observation])
    assert selected["fund_managers"]["present"]
    assert selected["fund_managers"]["value"] == []
    assert not selected["similar_stocks"]["present"]
