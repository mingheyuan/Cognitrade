"""Draft recovery and search accounting use the installed finance implementation."""

from domain_packs.finance_ashare.skills.fund_snapshot.skill import FundSnapshotSkill
from domain_packs.finance_ashare.tools import uzi_data_recovery, uzi_native_postfetch
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import search_budget
from research_system.market_data import agent_recovery, native_postfetch
from research_system.runtime import finance


def test_recovery_and_fund_acquisition_have_the_original_entry_points() -> None:
    assert finance.fund_snapshots.FundSnapshotSkill is FundSnapshotSkill
    assert agent_recovery.recover_uzi_draft_snapshots is uzi_data_recovery.recover_uzi_draft_snapshots
    assert native_postfetch.recover_snapshot_postfetch is uzi_native_postfetch.recover_snapshot_postfetch
    assert native_postfetch.VERSION == uzi_native_postfetch.VERSION


def test_registered_search_budget_preserves_the_highest_consumption() -> None:
    assert native_postfetch.normalize_search_budget is search_budget.normalize_search_budget
    receipt: dict[str, object] = {
        "scope": "stock_collection", "scope_id": "test", "cap": "6", "used": 2, "skipped": 1,
    }
    later = {**receipt, "cap": 5, "used": 3}
    assert native_postfetch.merge_search_budgets([receipt, later]) == later
    assert receipt["cap"] == "6"
