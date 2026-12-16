from typing import cast

from domain_packs.finance_ashare.subagents.uzi_methodology import build_quick_scan


def trap_snapshot(**data: object) -> dict[str, object]:
    return {
        "symbol": "600000",
        "snapshot_type": "trap",
        "facts": {"_uzi_raw_result": {"data": data}, "trap_level": "projected"},
    }


def test_last_matching_snapshot_and_first_symbol_control_display() -> None:
    a = trap_snapshot(trap_level="previous")
    b = trap_snapshot(trap_level="observed", signals_hit_count=0)
    c = trap_snapshot(trap_level="different")
    c["symbol"] = "600001"
    report = build_quick_scan([a, b, c], ["  600000 ", "600001"])
    assert report["symbol"] == "600000"
    assert report["trap_level"] == "observed"
    assert report["trap_signals_hit"] == 0
    assert "observed" in cast(str, report["markdown"])
    assert report["data_gap"] == ["1_financials", "2_kline", "10_valuation"]


def test_explicit_gap_overrides_populated_payload() -> None:
    row = trap_snapshot(trap_level="安全")
    row["quality_status"] = "  DATA_GAP "
    report = build_quick_scan([row], ["600000"])
    assert report["quality_status"] == "data_gap"
    assert report["trap_level"] is None
    assert report["risk_flags"] == ["decision_support_only", "trap_status_unknown"]
    assert report["risks"] == [
        "杀猪盘检测没有取得真实来源结果，安全等级未知",
        "数据维度缺口：1_financials, 2_kline, 10_valuation, 18_trap",
    ]


def test_evidence_names_are_deduplicated_before_limiting_to_two() -> None:
    item = {"name": "推广", "evidence_kws": ["开户", " ", "返利"]}
    row = trap_snapshot(
        signals_hit_detail=[item, {}, item, {"name": "流动性"}, {"name": "其他"}]
    )
    report = build_quick_scan([row], ["600000"])
    assert report["risks"] == ["推广（开户、返利）", "流动性"]
    markdown = cast(str, report["markdown"])
    assert "- 推广（开户、返利）\n- 流动性\n" in markdown


def test_unavailable_raw_projection_does_not_hide_legacy_trap_data() -> None:
    row: dict[str, object] = {
        "symbol": "600000",
        "snapshot_type": "trap",
        "facts": {
            "availability": "degraded",
            "trap_level": "观察",
            "_uzi_raw_result": {},
        },
    }
    report = build_quick_scan([row], ["600000"])
    assert report["trap_level"] == "观察"
    assert cast(dict[str, str], report["dimension_status"])["18_trap"] == "degraded"
    assert report["risk_flags"] == ["decision_support_only"]


def test_skipped_seats_appear_without_a_negative_score_in_markdown() -> None:
    report = build_quick_scan([], ["NVDA"])
    markdown = cast(str, report["markdown"])
    votes = cast(list[dict[str, object]], report["votes"])
    skipped = [row for row in votes if row["signal"] == "skip"]
    assert skipped
    for row in skipped:
        assert row["score"] == -1.0
        assert f"- {row['perspective_label']}：跳过 · {row['headline']}" in markdown
    assert "-1.0 分" not in markdown
