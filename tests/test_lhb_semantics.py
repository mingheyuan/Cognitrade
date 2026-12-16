"""Business meanings, overlap protection, and native-entry regressions."""
from datetime import date
from pathlib import Path
import runpy
from unittest.mock import Mock

from research_system.adapters.vendors.lhb_semantics import classify_lhb
from domain_packs.finance_ashare.subagents.uzi_panel_context import match_youzi_seats


def row(name, buy, sell, side="0", **extra):
    return {"营业部名称": name, "买入金额": buy, "卖出金额": sell,
            "上榜日": "20260702", "side": side, "reason": "日跌幅", **extra}


def test_matching_is_exactly_the_pinned_native_database_and_algorithm():
    path = Path(__file__).resolve().parents[1] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/lib/seat_db.py"
    native = runpy.run_path(str(path))
    records = [row(keyword, 1, 0) for profile in native["SEATS"].values() for keyword in profile["seats"]]
    records += [row("深股通专用", 1, 0), row("机构专用", 1, 0), row("未知营业部", 1, 0)]
    assert match_youzi_seats(records) == native["match_seats_in_lhb"](records)


def test_matched_buy_only_seat_is_included_and_multiple_nicknames_do_not_multiply_money():
    rows = [row("中信证券股份有限公司上海古北路证券营业部", "0.10", "0.03"),
            row("中信证券股份有限公司上海古北路证券营业部", "0.10", "0.03", "1"),
            row("深股通专用", 200, 300), row("深股通专用", 200, 300, "1"),
            row("普通营业部", 40, 20, "1"), row("机构专用", 60, 70, "1")]
    result = classify_lhb(rows, complete=True)
    assert {"孙哥", "古北路"} <= set(result["matched_youzi"])
    assert result["inst_vs_youzi"] == {
        "institutional_buy": 60, "institutional_sell": 70, "institutional_net": -10,
        "youzi_buy": 0.1, "youzi_sell": 0.03, "youzi_net": 0.07,
        "unclassified_buy": 240, "unclassified_sell": 320, "unclassified_net": -80,
    }
    assert result["lhb_unique_seat_count"] == 4
    assert result["unclassified_funds"]["groups"]["stock_connect"]["net"] == -100
    assert result["unclassified_funds"]["groups"]["unmatched_seat"]["net"] == 20


def test_equal_amount_anonymous_institutions_on_same_side_are_not_collapsed():
    result = classify_lhb([row("机构专用", 10, 30), row("机构专用", 10, 30),
                           row("机构专用", 10, 30, "1")], complete=True)
    assert result["lhb_unique_seat_count"] == 2
    assert result["inst_vs_youzi"]["institutional_net"] == -40


def test_channel_identity_wins_even_when_other_raw_text_matches_a_native_keyword():
    result = classify_lhb([row("沪股通专用", 10, 30, description="中信证券")], complete=True)
    assert result["matched_youzi"]  # Preserve native whole-record text matching.
    assert result["inst_vs_youzi"]["youzi_net"] == 0
    assert result["unclassified_funds"]["groups"]["stock_connect"]["net"] == -20


def test_overlap_and_missing_amounts_are_never_summed_or_replaced_with_zero():
    for records in ([row("机构专用", 100, 20), row("机构专用", 200, 40, reason="三日跌幅")],
                    [row("机构专用", None, 20)], [row("机构专用", float("nan"), 20)]):
        result = classify_lhb(records, complete=True)
        assert "inst_vs_youzi" not in result
        assert result["lhb_amount_status"]["status"] == "insufficient_evidence"


def test_native_runtime_entry_uses_corrected_coherent_collection_not_legacy_fallback(monkeypatch):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
    from domain_packs.finance_ashare.skills.lhb_snapshot.skill import LHBSnapshotSkill
    from research_system.runtime.platform.settings import Settings
    snapshot = {"facts": {"availability": "available", "lhb_count_30d": 1},
                "source": {"source_id": "akshare_lhb", "provider_id": "akshare_lhb"},
                "field_sources": {},
                "source_trace": [{"provider_id": "akshare_lhb", "status": "available"}]}
    run = Mock(return_value=snapshot)
    monkeypatch.setattr(LHBSnapshotSkill, "run", run)
    legacy = Mock(side_effect=AssertionError("sell-only legacy fallback must not run"))
    result = source_priority.prefer_dimension("16_lhb", "002371.SZ", legacy,
        settings=Settings.from_env(), as_of_date=date(2026, 7, 2))
    assert result["data"]["lhb_count_30d"] == 1
    assert result["source"] == "akshare_lhb"
    run.assert_called_once()
    legacy.assert_not_called()


def test_historical_projection_counts_dates_and_understands_native_listing_date():
    from research_system.market_data.historical import project_historical_dimension
    records = [row("机构专用", 1, 0, 上榜日=day) for day in ("20260825", "20260826", "20260924", "20260924")]
    projected, *_ = project_historical_dimension("16_lhb", {"lhb_records": records},
        as_of_date=date(2026, 9, 24), window_days=30)
    assert projected["lhb_count_30d"] == 2
    assert {record["上榜日"] for record in projected["lhb_records"]} == {"20260826", "20260924"}


def test_sse_one_sided_seat_disclosure_aggregates_without_breaking_primary_side_guard():
    sse_rows = [
        row("机构专用", 300, None, side="0", ts_code="688072.SH"),
        row("沪股通专用", 200, None, side="0", ts_code="688072.SH"),
        row("沪股通专用", None, 500, side="1", ts_code="688072.SH"),
        row("普通营业部", None, 100, side="1", ts_code="688072.SH"),
    ]
    result = classify_lhb(sse_rows, complete=True)
    assert result["lhb_amount_status"] == {"status": "success", "disclosure_rule": "sse_one_sided_seat_disclosure"}
    assert result["inst_vs_youzi"] == {
        "institutional_buy": 300.0, "institutional_sell": 0.0, "institutional_net": 300.0,
        "youzi_buy": 0.0, "youzi_sell": 0.0, "youzi_net": 0.0,
        "unclassified_buy": 200.0, "unclassified_sell": 600.0, "unclassified_net": -400.0,
    }
    # Primary side missing on SSE must still fail shut!
    broken_sse = [row("机构专用", None, None, side="0", ts_code="688072.SH")]
    bad_res = classify_lhb(broken_sse, complete=True)
    assert "inst_vs_youzi" not in bad_res
    assert bad_res["lhb_amount_status"]["reason"] == "missing_seat_amount"
