from typing import cast

from domain_packs.finance_ashare.subagents.uzi_methodology import build_features


def features_for_sections(**sections: object) -> dict[str, object]:
    return build_features(
        [{"snapshot_type": "fundamental", "symbol": "600000", "facts": sections}],
        "600000",
    )


def test_reported_zero_precedes_other_metric_keys_and_sections() -> None:
    out = features_for_sections(
        financial_abstract={
            "revenue": {"value": 0, "latest": "30亿"},
            "营业总收入": "1万亿",
        },
        financial_analysis={"revenue": 15},
    )
    assert out["revenue_latest_yi"] == 0.0
    assert (
        cast(dict[str, str], out["field_sources"])["revenue_latest_yi"]
        == "financial_abstract"
    )


def test_empty_first_section_is_distinct_from_missing_section() -> None:
    rows = {"financials": {"revenue": "2亿"}, "financial_analysis": {"revenue": "5亿"}}
    assert features_for_sections(**rows)["revenue_latest_yi"] == 2.0
    assert (
        features_for_sections(**rows, financial_abstract={})["revenue_latest_yi"] == 5.0
    )


def test_amount_units_are_normalized_per_observation() -> None:
    out = features_for_sections(
        financial_abstract_new={
            "revenue": "人民币1.25万亿",
            "net_profit": {"single": "3,000万元"},
            "equity": {"current": "¥5.2亿"},
            "total_assets": 1200000000,
        }
    )
    assert [
        out[k]
        for k in (
            "revenue_latest_yi",
            "net_profit_latest_yi",
            "equity_yi",
            "total_assets_yi",
        )
    ] == [12500.0, 0.3, 5.2, 12.0]


def test_annual_series_are_independent_and_sorted_by_reporting_year() -> None:
    years = [
        {
            "报告期": str(2020 + i) + "1231",
            "营业收入": 100 * 2**i,
            "净利润": -1 if i == 2 else 1,
            "ROE": 14 + i,
        }
        for i in range(5)
    ]
    report = features_for_sections(financial_abstract_history=years[::-1])
    assert report["revenue_growth_3y_cagr"] == 100.0
    assert report["roe_5y_min"] == 14.0
    assert report["roe_5y_above_15"] == 3
    assert report["consecutive_profit_years"] == 2
    assert report["net_profit_growth_3y"] == 0.0
    short = features_for_sections(financial_abstract_history=years[:3])
    assert short["roe_5y_min"] is None
    assert short["revenue_growth_3y_cagr"] is None
    assert short["consecutive_profit_years"] == 0


def test_pe_percentile_requires_250_positive_observations_and_includes_ties() -> None:
    history = [{"pe_ttm": 10}] * 124 + [{"pe": 11}] * 125 + [{"pe": 0}, {"pe": -2}]
    facts = {"spot": {"pe": 10, "valuation_history": history}}
    rows = [{"snapshot_type": "market", "symbol": "600000", "facts": facts}]
    assert build_features(rows, "600000")["pe_quantile_5y"] is None
    history.append({"PE(TTM)": 10})
    assert build_features(rows, "600000")["pe_quantile_5y"] == 50.0
