from typing import cast

from domain_packs.finance_ashare.subagents.fund_methodology import build_fund_analysis


def single_candidate(**fields: object) -> dict[str, object]:
    report = build_fund_analysis({"funds": [fields]})
    assert report["analysis_mode"] == "single_fund"
    assert report["recommendations"] == []
    return cast(list[dict[str, object]], report["candidates"])[0]


def test_three_year_return_precedes_observed_period_and_zero_is_evidence() -> None:
    fund = single_candidate(
        returns_pct={"year_3": 33.1, "since_inception": 0, "month_3": 0, "year_1": -2},
        risk={"period_start": "2021-01-01", "period_end": "2022-01-01"},
        fee_pct=0,
    )
    assert fund["metrics"] == {
        "return_1y": -2.0,
        "return_3y_annualized": 10.0,
        "fee": 0.0,
        "return_consistency": 33.3333,
    }
    assert fund["score_coverage"] == 0.5
    assert fund["quality_status"] == "degraded"


def test_since_inception_uses_actual_interval_and_distributions() -> None:
    fund = single_candidate(
        returns_pct={"since_inception": "21"},
        risk={
            "period_start": "2021-02-01T08:10:00",
            "period_end": "2023-02-01",
            "period_return_pct": 2,
        },
    )
    assert fund["metrics"] == {
        "return_3y_annualized": round((1.21 ** (365.2425 / 730) - 1) * 100, 4)
    }
    invalid = single_candidate(
        returns_pct={"since_inception": "21"},
        risk={"period_start": "2021-02-01bad", "period_end": "2023-02-01"},
    )
    assert invalid["metrics"] == {}
    assert invalid["quality_status"] == "data_gap"


def test_first_one_year_benchmark_record_determines_excess() -> None:
    records = [
        {"period": "近3月", "excess_return_pct": 1},
        {"period": "近 1 年"},
        {"period": "1年", "excess_return_pct": 5},
    ]
    fund = single_candidate(benchmark_performance=records)
    assert fund["metrics"] == {}
    assert fund["benchmark_performance"] == records
    assert "benchmark_excess_1y" in cast(list[str], fund["data_gap"])


def test_holdings_coverage_distinguishes_missing_from_inapplicable() -> None:
    fund = single_candidate(fund_name="指数联接", top_holdings=[{"symbol": "XYZ"}])
    coverage = cast(dict[str, object], fund["holdings_coverage"])
    assert coverage["direct_equity"] == "available"
    assert coverage["target_fund"] == coverage["lookthrough"] == "unavailable"
    plain = single_candidate(fund_type="股票型")
    assert (
        cast(dict[str, object], plain["holdings_coverage"])["target_fund"]
        == "not_applicable"
    )
    reported = {"direct_equity": "unavailable"}
    assert single_candidate(holdings_coverage=reported)["holdings_coverage"] == reported


def test_ties_keep_source_order_within_group_and_only_rank_eligible_peers() -> None:
    funds = [
        {
            "fund_type": kind,
            "fund_code": code,
            "returns_pct": {"year_1": 5, "year_3": 0},
            "risk": {"max_drawdown_pct": -10},
        }
        for kind, code in [("股票型/指数", "3"), ("债券型", "2"), ("股票型-主动", "1")]
    ]
    report = build_fund_analysis({"funds": funds})
    ranked = cast(list[dict[str, object]], report["candidates"])
    assert [(row["fund_code"], row["rank"], row["score"]) for row in ranked] == [
        ("3", 1, 50.0),
        ("1", 2, 50.0),
        ("2", None, None),
    ]
    assert ranked[0]["score_coverage"] == 0.65
    assert ranked[0]["quality_status"] == "degraded"
    assert [
        row["fund_code"]
        for row in cast(list[dict[str, object]], report["recommendations"])
    ] == ["3", "1"]
