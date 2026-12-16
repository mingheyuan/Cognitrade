from typing import cast

from domain_packs.finance_ashare.subagents.uzi_methodology import build_features


def statement_features(
    market: dict[str, object], **sections: object
) -> dict[str, object]:
    return build_features(
        [
            {
                "symbol": "600000",
                "snapshot_type": "market",
                "facts": {"spot": market},
                "source": {"vendor": "fixture"},
            },
            {"symbol": "600000", "snapshot_type": "fundamental", "facts": sections},
        ],
        "600000",
    )


def test_debt_components_use_distinct_sources_in_component_order() -> None:
    data = statement_features(
        {},
        financial_abstract={"short_term_loan": 3, "lease_debt": 2},
        financial_debt_new={"long_term_debt": 4, "year_non_current_debt": 5},
    )
    assert data["total_debt_yi"] == 14
    assert (
        cast(dict[str, str], data["field_sources"])["total_debt_yi"]
        == "financial_abstract+financial_debt_new"
    )
    assert data["assumptions"] == [
        "short_term_debt + long_term_debt + current_portion + bonds + lease_liabilities"
    ]
    direct = statement_features(
        {}, financial_abstract={"short_term_loan": 3, "total_debt": 0}
    )
    assert direct["total_debt_yi"] == 0
    assert direct["assumptions"] == []


def test_derived_margins_keep_their_reported_amounts_and_denominators() -> None:
    data = statement_features(
        {},
        financial_abstract={"free_cash_flow": 8, "revenue": 80, "net_profit": 5},
        financial_cash_new={"operating_cash_flow": 10, "capex": 3},
        financial_benefit_new={"operating_income_total": 40, "research_expense": 2},
    )
    assert data["fcf_latest_yi"] == 8
    assert data["fcf_margin"] == 17.5
    assert data["rd_intensity"] == 5
    assert data["net_margin"] == 6.25
    assert data["ocf_to_net_income_ratio"] == 2
    assert (
        cast(dict[str, str], data["field_sources"])["ocf_to_net_income_ratio"]
        == "financial_cash_new+financial_abstract"
    )
    assert data["assumptions"] == ["operating_cash_flow_yi / net_profit_latest_yi"]


def test_bank_roe_and_percentage_scale_are_independent_of_raw_ratio() -> None:
    data = statement_features(
        {"dividend_yield": 0.04},
        banking_metrics={"roe": 0.16},
        financial_abstract={
            "roe": 0.19,
            "gross_margin": 1.0,
            "debt_ratio": 1.2,
            "current_ratio": 0.5,
            "profit_growth": -0.5,
        },
    )
    assert data["roe"] == data["roe_latest"] == 16
    assert data["gross_margin"] == 100
    assert data["debt_ratio"] == 1.2
    assert data["current_ratio"] == 0.5
    assert data["profit_growth"] == -50
    assert data["dividend_yield"] == 4
    assert cast(dict[str, str], data["field_sources"])["roe"] == "banking_metrics"


def test_price_sales_derivation_and_source_depend_on_market_input() -> None:
    market: dict[str, object] = {"market_cap": 120, "price": 10}
    data = statement_features(market, financial_abstract={"revenue": 40})
    assert data["ps"] == 3
    assert data["shares_outstanding_yi"] == 12
    assert (
        cast(dict[str, str], data["field_sources"])["ps"]
        == "market_snapshot+financial_abstract"
    )
    assert "ps=market_cap/revenue" in cast(list[str], data["feature_derivations"])
    market["ps"] = 0
    direct = statement_features(market, financial_abstract={"revenue": 40})
    assert direct["ps"] == 0
    assert cast(dict[str, str], direct["field_sources"])["ps"] == "market_snapshot"
    assert "ps=market_cap/revenue" not in cast(list[str], direct["feature_derivations"])


def test_zero_denominators_leave_ratios_missing() -> None:
    data = statement_features(
        {"market_cap": 0, "price": 0},
        financial_abstract={
            "revenue": 0,
            "cash": 8,
            "net_profit": 0,
            "operating_income_total": 0,
            "research_expense": 4,
            "ocf": 2,
            "capex": 3,
        },
    )
    for field in (
        "net_margin",
        "ocf_to_net_income_ratio",
        "ps",
        "cash_to_marketcap_ratio",
        "rd_intensity",
        "fcf_margin",
    ):
        assert data[field] is None
        assert field in cast(list[str], data["data_gap"])
    assert data["fcf_positive"] is False
