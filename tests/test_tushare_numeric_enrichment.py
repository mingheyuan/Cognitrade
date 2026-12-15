from __future__ import annotations

from copy import deepcopy
from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from research_system.adapters.tushare.fundamental import TuShareFundamentalAdapter
from research_system.adapters.tushare.market import TuShareMarketAdapter
from research_system.adapters.tushare.numeric import (
    enrich_basic,
    financial_extra_projection,
    visible_dividends,
)
from research_system.adapters.tushare.research import (
    enrich_chain,
    enrich_governance,
    enrich_peers,
    enrich_research,
)
from research_system.adapters.tushare.valuation import enrich_valuation

CODE = "002371.SZ"
CUTOFF = date(2026, 9, 24)


class Queries:
    target = CUTOFF

    def __init__(self, **responses):
        self.responses = responses
        self.calls = []

    def rows(self, api, **kwargs):
        assert kwargs.get("optional") is True
        self.calls.append((api, kwargs))
        value = self.responses.get(api, [])
        if isinstance(value, Exception):
            raise value
        return deepcopy(value)


def test_basic_uses_same_day_observations_and_correct_units_without_current_metadata():
    q = Queries(daily=[{"trade_date": "20260924", "open": 21, "high": 22, "low": 20,
                        "pre_close": 20, "pct_chg": 0, "vol": 100, "amount": 250}],
                stock_company=[{"ts_code": CODE, "introduction": "CURRENT"}])
    original = {"price": 21, "open": 19, "observed_at": "2026-09-24", "_tushare_daily_basic": {
        "trade_date": "20260924", "float_share": 50, "free_share": 40,
        "turnover_rate": 0, "dv_ttm": 0, "total_mv": 120000, "circ_mv": 100000,
    }}
    result = enrich_basic(q, CODE, True, original)
    assert result["open"] == 19  # a prior acquired value is preserved
    assert result["change_pct"] == result["turnover_rate"] == result["dividend_yield_ttm"] == 0
    assert result["float_shares"] == 500000
    assert result["free_shares"] == 400000
    assert result["volume"] == 100
    assert result["volume_unit"] == "hands"
    assert result["turnover"] == 250000
    assert result["amplitude"] == 10
    assert result["market_cap"] == "12.0亿"
    assert "intro" not in result
    assert "stock_company" not in [api for api, _ in q.calls]
    assert "_tushare_daily_basic" not in result
    assert "_tushare_daily_basic" in original  # no mutation of cached payload
    assert result["_field_provenance"]["volume"]["origin"] == "direct"


@pytest.mark.parametrize("day", ["20260925", "20260923", "invalid"])
def test_basic_does_not_mix_future_or_different_session_valuation(day):
    q = Queries()
    result = enrich_basic(q, CODE, True, {"observed_at": "20260924", "_tushare_daily_basic": {
        "trade_date": day, "dv_ttm": 9, "total_mv": 12345,
    }})
    assert "dividend_yield_ttm" not in result
    assert all("trade_date" not in params for api, params in q.calls if api == "daily")


def test_current_basic_profile_is_optional_and_does_not_invent_chairman():
    q = Queries(daily=TimeoutError(), stock_company=[{"ts_code": CODE, "com_name": "Company",
        "introduction": "Business", "employees": 0, "chairman": "Legal representative"}])
    result = enrich_basic(q, CODE, False, {"price": 10, "_tushare_daily_basic": {"trade_date": "20260924"}})
    assert result["full_name"] == "Company"
    assert result["staff_num"] == 0
    assert result["price"] == 10
    assert "chairman" not in result
    assert result["legal_rep"] == "Legal representative"  # official stock_company definition
    assert result["_field_provenance"]["full_name"]["origin"] == "direct"


def test_basic_chairman_requires_unique_visible_active_term():
    base = {"ts_code": CODE, "title": "董事长", "name": "A", "ann_date": "20260101", "begin_date": "20260101"}
    q = Queries(stk_managers=[base,
        {**base, "name": "Future", "ann_date": "20260925"},
        {**base, "name": "Assistant", "title": "董事长助理"},
        {**base, "name": "Past", "end_date": "20260102"},
    ])
    assert enrich_basic(q, CODE, True, {"_tushare_daily_basic": {}})["chairman"] == "A"
    ambiguous = Queries(stk_managers=[base, {**base, "name": "B"}])
    assert "chairman" not in enrich_basic(ambiguous, CODE, True, {"_tushare_daily_basic": {}})


def test_realtime_quote_replaces_old_session_and_keeps_separate_valuation_date():
    q = Queries(rt_k=[{"ts_code": CODE, "trade_time": "2026-09-24 14:35:00", "close": 21,
                      "pre_close": 20, "high": 22, "low": 20, "vol": 15000, "amount": 315000}])
    result = enrich_basic(q, CODE, False, {"price": 19, "latest_price": 19, "open": 18,
        "observed_at": "2026-09-23", "valuation_date": "2026-09-23", "pe_ttm": 30,
        "_tushare_daily_basic": {}, "_tushare_stock_basic": {}, "_tushare_indicator_rows": []})
    assert q.calls[0][0] == "rt_k"
    assert result["price"] == result["latest_price"] == 21
    assert result["volume"] == 150 and result["volume_unit"] == "hands"
    assert result["turnover"] == result["amount"] == 315000
    assert result["change_pct"] == pytest.approx(5)
    assert result["observed_at"] == "2026-09-24T14:35:00+08:00"
    assert "open" not in result  # no stale session price
    assert result["valuation_date"] == "2026-09-23" and result["pe_ttm"] == 30
    assert result["_field_provenance"]["volume"]["source_interface"] == "rt_k"


@pytest.mark.parametrize("quote", [
    {"ts_code": CODE, "close": 99},
    {"ts_code": "600000.SH", "close": 99, "trade_time": "2026-09-24 15:00:00"},
    {"ts_code": CODE, "close": 99, "trade_time": "2026-09-25 15:00:00"},
    {"ts_code": CODE, "close": 99, "trade_time": "2026-09-22 15:00:00"},
])
def test_realtime_quote_rejects_wrong_stock_future_stale_or_undated_observations(quote):
    q = Queries(rt_k=[quote])
    assert enrich_basic(q, CODE, False, {"price": 20, "observed_at": "2026-09-23", "_tushare_daily_basic": {}})["price"] == 20
    q = Queries(rt_k=[quote])
    enrich_basic(q, CODE, True, {})
    assert "rt_k" not in [api for api, _ in q.calls]


def test_governance_holder_trade_display_alias_requires_records():
    rows = [{"ann_date": "20260901", "holder_name": "A", "change_vol": 100}]
    result = enrich_governance(Queries(), CODE, True, {"insider_trades_1y": rows})
    assert result["insider"] == rows
    assert result["_field_provenance"]["insider"]["source_interface"] == "stk_holdertrade"
    assert "insider" not in enrich_governance(Queries(), CODE, True, {"insider_trades_1y": []})


def test_research_document_links_require_exact_stock_date_title_and_broker():
    base = {"ts_code": CODE, "trade_date": "20260924", "title": "Report", "inst_csname": "Broker", "url": "https://example.com/r.pdf"}
    q = Queries(research_report=[base, {**base, "ts_code": "600000.SH"},
        {**base, "trade_date": "20260925"}, {**base, "title": "Unsafe", "url": "javascript:alert(1)"}])
    result = enrich_research(q, CODE, {"recent_reports": [
        {"date": "2026-09-24", "title": "Report", "broker": "Broker"},
        {"date": "2026-09-24", "title": "Report", "broker": "Other"}]})
    assert result["recent_reports"][0]["pdf"] == base["url"]
    assert "pdf" not in result["recent_reports"][1]
    assert len(result["research_documents"]) == 2
    assert all("pdf" not in r for r in result["research_documents"] if r["title"] == "Unsafe")
    assert result["_field_provenance"]["recent_reports[].pdf"]["join"] == "exact_publication_date_title_broker"
    fallback = enrich_research(Queries(research_report=[base]), CODE, {})
    assert fallback["recent_reports"][0]["pdf"] == base["url"]


def test_native_dcf_is_a_model_from_visible_annual_profit_not_market_price():
    q = Queries(income=[
        {"end_date": "20260630", "ann_date": "20260801", "n_income_attr_p": 8e8},
        {"end_date": "20251231", "ann_date": "20260301", "f_ann_date": "20261001", "n_income_attr_p": 99e8},
        {"end_date": "20251231", "ann_date": "20260301", "report_type": "6", "n_income_attr_p": 66e8},
        {"end_date": "20251231", "ann_date": "20260301", "report_type": "1", "n_income_attr_p": 1e8},
    ])
    result = enrich_valuation(q, CODE, {"pe": 20, "_tushare_daily_basic": {"trade_date": "20260924", "close": 500}})
    assert result["pe"] == 20
    assert result["dcf_simple"]["assumptions"] == {
        "fcf_latest": 8e7, "growth_5y": .10, "growth_terminal": .03, "wacc": .10,
    }
    assert result["dcf_basis"]["financial_period"] == "2025-12-31"
    assert result["dcf_basis"]["published_at"] == "2026-03-01"
    assert "not reported FCF" in result["dcf_basis"]["cash_flow_input"]
    assert "dcf_sensitivity" not in result  # no assumed share count
    assert "_tushare_daily_basic" not in result
    assert result["_field_provenance"]["dcf"]["origin"] == "derived"


def test_dcf_per_share_matrix_requires_real_share_count_and_observed_price():
    q = Queries(income=[{"end_date": "20251231", "ann_date": "20260301", "n_income_attr_p": 1e8}])
    result = enrich_valuation(q, CODE, {"_tushare_daily_basic": {
        "trade_date": "20260924", "close": 50, "total_share": 2000,
    }})
    matrix = result["dcf_sensitivity"]
    assert matrix["current_price"] == 50
    # WACC=10%, growth=10% uses the same native default DCF assumptions.
    assert matrix["values"][2][2] == round(result["dcf_simple"]["intrinsic_value_total"] / 20e6, 2)
    assert len(matrix["values"]) == 5
    assert all(len(row) == 4 for row in matrix["values"])


@pytest.mark.parametrize("income", [[], [{"end_date": "20251231", "ann_date": "20260301", "n_income_attr_p": -5}], TimeoutError()])
def test_failed_or_nonpositive_dcf_inputs_keep_acquired_valuation(income):
    result = enrich_valuation(Queries(income=income), CODE, {"pe": 0, "pb": 3, "_tushare_daily_basic": {}})
    assert result == {"pe": 0, "pb": 3}


def test_existing_dcf_is_preserved_and_private_cache_is_always_removed():
    q = Queries()
    assert enrich_valuation(q, CODE, {"dcf": "prior model", "_tushare_daily_basic": {}}) == {"dcf": "prior model"}
    assert q.calls == []


def test_legacy_raw_pledge_event_cache_cannot_publish_controller_ratio():
    q = Queries(stk_managers=[])
    result = enrich_governance(q, CODE, True, {"_tushare_pledge_rows": [
        {"ann_date": "20240102", "start_date": "20240101", "release_date": "20261001", "is_release": "是", "pledge_amount": 20},
        {"ann_date": "20260602", "start_date": "20260601", "is_release": "是", "pledge_amount": 10},
        {"ann_date": "20260702", "start_date": "20260701", "release_date": "20260801", "is_release": "是", "pledge_amount": 5},
        {"ann_date": "20260925", "start_date": "20260901", "pledge_amount": 999},
    ]})
    assert "pledge" not in result
    assert "active_pledge_observations" not in result
    assert "pledge_observations" not in result
    assert "_tushare_pledge_rows" not in result


def test_chairman_change_is_derived_from_visible_distinct_terms_not_vice_chairman_or_future_terms():
    def term(name, begin, ann, title="董事长", **kwargs):
        return {"name": name, "title": title, "begin_date": begin, "ann_date": ann, **kwargs}
    q = Queries(stk_managers=[
        term("A", "20220101", "20220101"),
        term("B", "20260101", "20260101", end_date="20280101"),
        term("B", "20260801", "20260802"),  # reappointment, not turnover
        term("Vice", "20260701", "20260701", title="副董事长"),
        term("Future", "20260901", "20261001"),
        term("Unknown", "20260901", None),
    ])
    result = enrich_governance(q, CODE, True, {})
    assert result["chairman_turnover"] == [{"from": "A", "to": "B", "effective_date": "2026-01-01", "ann_date": "2026-01-01"}]
    assert len(result["chairman_terms"]) == 3
    assert result["chairman_terms"][1]["end_date"] is None
    assert result["chairman_coverage"]["complete_history_claimed"] is False
    assert q.calls[0][1]["paginate"] is True
    assert enrich_governance(Queries(stk_managers=PermissionError()), CODE, True, {}) == {}


def test_quoted_broker_targets_are_separate_from_native_eps_times_pe_and_period_rows_are_deduplicated():
    base = {"report_date": "20260920", "org_name": "Broker", "report_title": "Report", "author_name": "Analyst", "min_price": 20, "max_price": 30}
    result = enrich_research(Queries(), CODE, {"target_price_avg": 100, "_tushare_report_rows": [
        {**base, "quarter": "2026Q4"}, {**base, "quarter": "2027Q4"},
        {**base, "report_date": "20260925", "min_price": 900},
        {**base, "report_title": "Invalid", "min_price": 40},
    ]})
    assert result["target_price_avg"] == 100
    assert result["target_avg"] == "¥100.0"
    assert len(result["broker_target_price_ranges"]) == 1
    bounds = result["broker_target_price_ranges"][0]
    assert (bounds["minimum"], bounds["maximum"]) == (20, 30)
    assert "not EPS" in bounds["basis"]
    assert "_tushare_report_rows" not in result


def test_conflicting_broker_period_rows_do_not_create_fictitious_consensus():
    base = {"report_date": "20260920", "org_name": "Broker", "report_title": "Report", "author_name": "Analyst"}
    result = enrich_research(Queries(), CODE, {"_tushare_report_rows": [
        {**base, "min_price": 20}, {**base, "min_price": 30},
    ]})
    assert result == {}


def dividend(**kwargs):
    return {"ts_code": CODE, "end_date": "20251231", "ann_date": "20260301", "imp_ann_date": "20260601",
            "ex_date": "20260620", "div_proc": "实施", "cash_div_tax": .3, **kwargs}


def test_dividends_require_implementation_and_all_publication_dates_visible():
    visible = visible_dividends([
        dividend(), dividend(imp_ann_date="20260602", cash_div_tax=.4),
        dividend(ann_date="20260925"), dividend(imp_ann_date="20260925"),
        dividend(ex_date="20260925"), dividend(div_proc="预案"), dividend(ann_date=None, imp_ann_date=None),
    ], CUTOFF)
    assert len(visible) == 1
    assert visible[0]["cash_div_tax"] == .4


def test_financial_projection_uses_annual_dupont_and_native_announcement_year_dividends():
    native = {"financial_years": ["2024", "2025"]}
    financial_extra_projection({"indicator": [
        {"end_date": "20260630", "netprofit_margin": 99, "assets_turn": 99, "debt_to_assets": 99},
        {"end_date": "20251231", "netprofit_margin": 20, "assets_turn": .5, "debt_to_assets": 50, "grossprofit_margin": 0},
        {"end_date": "20241231", "netprofit_margin": 15},
    ], "dividends": [dividend(cash_div_tax=.3), dividend(end_date="20260630", ex_date="20260901", cash_div_tax=.2),
                       dividend(ann_date="20250101", cash_div_tax=0)]}, native)
    assert native["dupont"] == {"net_margin_pct": 20, "asset_turnover": .5, "equity_multiplier": 2,
        "roe_reconstructed_pct": 20, "roe_quality": "margin_driven"}
    assert native["gross_margin_history"] == [None, 0]
    assert native["net_margin_history"] == [15, 20]
    assert native["dividend_years"] == ["2026"]
    assert native["dividend_amounts"] == [5]
    assert native["dividend_yields"] == [.25]  # exact native compatibility heuristic
    assert native["dividend_yields_basis"]["hypothesis"] is True
    assert native["dividend_yields_basis"]["measured_yield"] is False
    assert native["_field_provenance"]["dividend_yields"]["hypothesis"] is True


def test_financial_adapter_wires_visible_dividends_and_keeps_statements_on_dividend_failure():
    client = MagicMock()
    common = {"end_date": "20251231", "ann_date": "20260301"}
    client.income.return_value = pd.DataFrame([{**common, "n_income_attr_p": 1e8}])
    client.fina_indicator.return_value = pd.DataFrame([{**common, "netprofit_margin": 20, "assets_turn": .5, "debt_to_assets": 50}])
    client.query.return_value = pd.DataFrame([dividend()])
    with patch("research_system.adapters.tushare.fundamental.create_tushare_client", return_value=client):
        adapter = TuShareFundamentalAdapter("test-only")
        result = adapter.get_fundamental_snapshot(symbol=CODE, as_of_date=CUTOFF)
        assert result["financial_data"]["dividend_amounts"] == [3]
        assert result["financial_data"]["dupont"]["roe_reconstructed_pct"] == 20
        client.query.side_effect = TimeoutError()
        result = adapter.get_fundamental_snapshot(symbol=CODE, as_of_date=CUTOFF)
    assert result["financial_data"]["net_profit_history"] == [1]
    assert "dividend_amounts" not in result["financial_data"]
    assert "dividends" in result["unavailable_interfaces"]


def test_market_overview_reuses_same_client_for_enrichment_without_changing_host_units():
    client = MagicMock()
    client.daily_basic.return_value = pd.DataFrame([{"trade_date": "20260924", "close": 20, "total_mv": 100000, "dv_ttm": 0}])
    client.query.return_value = pd.DataFrame([{"trade_date": "20260924", "high": 22, "low": 20, "pre_close": 20, "vol": 10, "amount": 2, "pct_chg": 0}])
    with patch("research_system.adapters.tushare.market.create_tushare_client", return_value=client) as factory:
        result = TuShareMarketAdapter("test-only").get_market_overview(symbol=CODE, as_of_date=CUTOFF)
    factory.assert_called_once()
    assert result["market_cap"] == 1e9  # host overview stays CNY, not display 亿
    assert result["amount"] == 2000
    assert result["volume"] == 10
    assert result["pct_change"] == result["dividend_yield_ttm"] == 0
    assert result["full_name"] is None
    assert result["_field_provenance"]["amount"]["origin"] == "derived"
    assert all(call.args[0] != "stock_company" for call in client.query.call_args_list)


def test_basic_history_adjusts_split_and_uses_year_end_baseline_not_first_trading_day():
    q = Queries(daily=[
        {"trade_date": "20251231", "close": 100, "high": 101, "low": 99},
        {"trade_date": "20260105", "close": 60, "high": 61, "low": 59},
        {"trade_date": "20260924", "close": 65, "high": 66, "low": 64},
        {"trade_date": "20260925", "close": 999, "high": 1000, "low": 999},
    ], adj_factor=[{"trade_date": "20251231", "adj_factor": 1},
        {"trade_date": "20260105", "adj_factor": 2}, {"trade_date": "20260924", "adj_factor": 2},
        {"trade_date": "20260925", "adj_factor": 4}], fina_indicator=[
        {"end_date": "20260630", "ann_date": "20260801", "bps": 8},
        {"end_date": "20260630", "ann_date": "20260925", "bps": 999},
    ])
    result = enrich_basic(q, CODE, True, {"_tushare_daily_basic": {}, "observed_at": "20260924"})
    assert result["bps"] == 8
    assert result["high_52w"] == 66
    assert result["low_52w"] == 49.5
    assert result["ytd_return_pct"] == pytest.approx(30)
    assert result["price_history_basis"]["window_end"] == "2026-09-24"
    q.responses["adj_factor"] = []
    no_factors = enrich_basic(q, CODE, True, {"_tushare_daily_basic": {}})
    assert "ytd_return_pct" not in no_factors
    assert "high_52w" not in no_factors


def test_research_recent_forecasts_use_matching_year_report_and_upside_uses_visible_price():
    raw = {"report_date": "20260920", "org_name": "B", "report_title": "R", "quarter": "2026Q4", "eps": 0, "pe": 20}
    data = {"target_price_avg": 60, "_tushare_report_rows": [raw, {**raw, "quarter": "2027Q4", "eps": 99}],
            "recent_reports": [{"date": "2026-09-20", "broker": "B", "title": "R"}]}
    result = enrich_research(Queries(daily=[{"trade_date": "20260924", "close": 50}, {"trade_date": "20260925", "close": 999}]), CODE, data)
    assert result["upside"] == "+20.0%"
    assert result["recent_reports"][0]["eps_2026"] == 0
    assert result["recent_reports"][0]["pe_2026"] == 20
    assert "eps_2027" not in result["recent_reports"][0]


def test_peer_comparisons_never_mix_financial_periods_and_preserve_negative_or_zero_values():
    other = "600001.SH"
    def annual(period, margin, growth, ann="20260301"):
        return {"end_date": period, "ann_date": ann, "roe_waa": 0, "grossprofit_margin": margin, "or_yoy": growth}
    result = enrich_peers(Queries(), CODE, {"valuation_date": "2026-09-24",
        "peer_table": [{"code": CODE, "is_self": True}, {"code": other}, {"code": "600002.SH"}],
        "_tushare_peer_rows": [{"ts_code": other, "trade_date": "20260924", "total_mv": 100}],
        "_tushare_peer_financials": {CODE: [annual("20251231", 30, -10)],
            other: [annual("20241231", 90, 90), annual("20251231", 20, -20)],
            "600002.SH": [annual("20251231", 99, 99, "20260925")]}})
    assert result["gross_margin_vs"] == "+10.0pp"
    assert result["growth_vs"] == "+10.0pp"
    assert result["roe_vs"] == "+0.0pp"
    assert result["peer_comparison_basis"]["growth_vs"]["sample_size"] == 1
    assert result["peer_comparison_basis"]["growth_vs"]["selected_peer_count"] == 2
    assert result["peer_table"][0]["roe"] == 0
    assert len(result["peers_top20_raw"]) == 1
    assert all(not key.startswith("_tushare_") for key in result)


def test_chain_current_business_uses_native_rule_but_historical_industry_remains_separate_hypothesis():
    q = Queries(stock_company=[{"ts_code": CODE, "main_business": "半导体设备生产", "business_scope": "设备制造"}])
    current = enrich_chain(q, CODE, False, {})
    assert current["upstream"] == "晶圆代工、光刻机、EDA 工具、材料"
    assert current["downstream"] == "半导体设备生产"
    assert current["chain_inference_basis"]["verified_customer_supplier_relationship"] is False
    assert current["_field_provenance"]["upstream"]["hypothesis"] is True
    q.calls.clear()
    historical = enrich_chain(q, CODE, True, {"_tushare_industry": "半导体设备", "_tushare_company": {"main_business": "FUTURE"}})
    assert "upstream" not in historical
    assert "downstream" not in historical
    assert "ths_zyjs" not in historical
    assert historical["industry_chain_hypothesis"]["hypothesis"] is True
    assert q.calls == []
