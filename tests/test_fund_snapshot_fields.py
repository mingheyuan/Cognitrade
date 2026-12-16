from datetime import date

from domain_packs.finance_ashare.skills.fund_snapshot.skill import FundSnapshotSkill


def test_requested_funds_preserve_order_and_first_ranking_row() -> None:
    selected = FundSnapshotSkill()._select_candidates(
        [
            {"代码": "000001", "基金简称": "甲", "近1年": 12},
            {"基金代码": "000002", "近1年": 0},
            {"代码": "000001", "基金简称": "乙", "近1年": 16},
        ],
        catalog={"000002": {"fund_name": "丙"}},
        requested_codes=["000002", "000001"],
        category="ETF",
        limit=2,
        investment_cycle="long_term",
    )
    assert [(row["fund_name"], row["returns_pct"]) for row in selected] == [
        ("丙", {"year_1": 0.0}),
        ("甲", {"year_1": 12.0}),
    ]


def test_missing_return_and_zero_have_different_ranking_semantics() -> None:
    selected = FundSnapshotSkill()._select_candidates(
        [
            {"代码": "000001", "近3年": "—"},
            {"代码": "000003", "近3年": -3},
            {"代码": "000002", "近3年": 0},
        ],
        catalog={},
        requested_codes=[],
        category="全部",
        limit=3,
        investment_cycle="long_term",
    )
    assert [row["fund_code"] for row in selected] == ["000002", "000003"]


def test_holding_period_prefers_explicit_date_even_when_it_is_invalid() -> None:
    end = FundSnapshotSkill._holding_period_end
    assert end("2024年第一季度（2024-02-29）") == date(2024, 2, 29)
    assert end("2025年第一季度（2025-02-29）") is None
    assert end("2025年第一季度") == date(2025, 3, 31)


def test_nav_window_uses_last_valid_observations_in_chronological_order() -> None:
    navs = FundSnapshotSkill._normalize_nav(
        [
            {"净值日期": "2026-04-01", "净值": 0.8},
            {"净值日期": "2026-04-04", "净值": 0},
            {"净值日期": "2026-04-03", "净值": 1.5},
            {"净值日期": "2026-04-02", "净值": 2},
        ],
        max_rows=2,
    )
    assert FundSnapshotSkill._risk_metrics(navs) == {
        "observation_count": 2,
        "max_drawdown_pct": -25.0,
        "annualized_volatility_pct": None,
        "period_return_pct": -25.0,
        "period_start": "2026-04-02",
        "period_end": "2026-04-03",
    }


def test_scale_converts_raw_units_only_once_and_keeps_zero_base_undefined() -> None:
    rows = FundSnapshotSkill._normalize_scale_history(
        [
            {"FSRQ": "2025-12-31", "QMZFE": 0, "QMJZC": 200000000},
            {
                "FSRQ": "2026-03-31",
                "total_shares_100m": 1,
                "QMZFE": 400000000,
                "QMJZC": 150000000,
                "QJSG": 200000000,
                "QJSH": 100000000,
            },
        ]
    )
    change = FundSnapshotSkill._scale_change(rows)
    assert change["latest_total_shares_100m"] == 1
    assert change["latest_net_flow_100m_shares"] == 1
    assert change["total_share_change_pct"] is None
    assert change["net_asset_change_pct"] == -25
