from typing import cast

from domain_packs.finance_ashare.subagents.uzi_methodology import build_features


def snapshot(kind: str, **facts: object) -> dict[str, object]:
    return {
        "symbol": "600000",
        "snapshot_type": kind,
        "snapshot_date": "2026-11-10",
        "facts": facts,
    }


def test_display_name_and_metric_projection_use_separate_snapshot_order() -> None:
    first = snapshot("fundamental", info={"name": "A"}, financials={"eps": 10})
    second = snapshot("fundamental", info={"name": "B"}, financials={"eps": 1.5})
    other = snapshot("market", spot={"price": 15})
    other["symbol"] = "600001"
    data = build_features([other, first, second], "600000")
    assert data["name"] == "A"
    assert data["eps"] == 1.5
    assert data["price"] is None


def test_research_counts_brokers_once_and_ratings_per_report() -> None:
    reports = [
        {
            "股票简称": "甲",
            "行业": "市场服务",
            "机构": "机构甲",
            "东财评级": "增持",
            "2026-盈利预测-收益": 3,
        },
        {"broker": "机构甲", "rating": "中性", "consensus_eps_2026": 2},
        {"机构": "机构乙"},
    ]
    data = build_features(
        [
            snapshot("research", reports=reports),
            snapshot("fundamental", financials={"eps": 2}),
        ],
        "600000",
    )
    assert data["name"] == "甲"
    assert data["industry"] == data["sector"] == "市场服务"
    assert data["research_coverage"] == 2
    assert data["buy_rating_pct"] == 50.0
    assert data["consensus_growth_to_2026"] == 25.0


def test_sentiment_accepts_a_seven_day_old_rank_and_rejects_older_data() -> None:
    rank = [{"item": "rank", "value": 2}, {"item": "marketAllCount", "value": 5}]
    for day, expected in [("20261103", 75.0), ("20261102", None)]:
        items = [*rank, {"item": "calcTime", "value": day}]
        out = build_features([snapshot("sentiment", hot_rank_latest=items)], "600000")
        assert out["sentiment_heat"] == expected


def test_empty_lhb_series_is_distinct_from_missing_or_degraded_data() -> None:
    row = snapshot("lhb", lhb_statistics=[])
    assert build_features([row], "600000")["lhb_30d_count"] == 0.0
    row["degraded"] = True
    assert build_features([row], "600000")["lhb_30d_count"] is None
    assert build_features([snapshot("lhb")], "600000")["lhb_30d_count"] is None


def test_lhb_uses_maximum_disclosed_count_before_date_count() -> None:
    dated = [
        {"trade_date": date}
        for date in ("20261010", "20261011", "20261110", "20261111")
    ]
    assert (
        build_features([snapshot("lhb", lhb_statistics=dated)], "600000")[
            "lhb_30d_count"
        ]
        == 2.0
    )
    entries = [*dated, {"count": 3}, {"上榜次数": 6}]
    assert (
        build_features([snapshot("lhb", lhb_statistics=entries)], "600000")[
            "lhb_30d_count"
        ]
        == 6.0
    )


def test_notices_and_events_share_deduplicated_headlines() -> None:
    data = build_features(
        [
            snapshot(
                "notice", recent_notices=[{"公告标题": "回购"}, {"title": "半年报"}]
            ),
            snapshot("events", event_notices=[{"标题": " 回购 "}, {}]),
        ],
        "600000",
    )
    assert data["recent_events_count"] == 2
    assert data["has_positive_catalyst"] is True
    assert (
        cast(dict[str, str], data["field_sources"])["recent_events_count"]
        == "events_snapshot+notice_snapshot"
    )


def test_fund_products_are_not_counted_as_managers() -> None:
    data = build_features(
        [snapshot("fund_holders", holders=[{"name": "产品"}])], "600000"
    )
    assert data["fund_manager_count"] is None
    assert "fund_manager_count" in cast(list[str], data["data_gap"])
    data = build_features([snapshot("fund_holders", fund_managers=[])], "600000")
    assert data["fund_manager_count"] == 0.0
    assert "fund_manager_count" in cast(list[str], data["available_fields"])
