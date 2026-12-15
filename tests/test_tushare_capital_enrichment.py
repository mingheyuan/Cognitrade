from copy import deepcopy
from datetime import date
from unittest.mock import patch

from research_system.adapters.vendors.tushare_capital_enrichment import enrich_capital_flow
from research_system.adapters.vendors.tushare_signal_adapter import TuShareCapitalFlowAdapter

CODE = "002371.SZ"


def test_enrichment_does_not_reintroduce_native_first_last_quarter_label():
    history = [{"日期": "2026-06-30", "股东户数": 90}, {"日期": "2026-03-31", "股东户数": 100}]
    result = enrich_capital_flow(Queries({}), CODE, {"holder_count_history": history})
    assert "holders_trend" not in result
    history[-1]["股东户数"] = None
    result = enrich_capital_flow(Queries({}), CODE, {"holder_count_history": history})
    assert "holders_trend" not in result


class Queries:
    target = date(2026, 9, 24)

    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def rows(self, api, **params):
        self.calls.append((api, params))
        value = self.responses.get(api, [])
        if callable(value):
            value = value(params)
        if isinstance(value, Exception):
            raise value
        return deepcopy(value)


def fund(**changes):
    return {"symbol": CODE, "ts_code": "000001.OF", "end_date": "20260630", "ann_date": "20260801",
            "amount": 100, "stk_float_ratio": 0.3, **changes}


def test_northbound_top10_never_fills_all_stock_flow_or_holdings():
    q = Queries({"hsgt_top10": [{"ts_code": CODE, "trade_date": "20260924", "net_amount": 50, "rank": 3},
                               {"ts_code": "000001.SZ", "trade_date": "20260924", "net_amount": 999},
                               {"ts_code": CODE, "trade_date": "20260925", "net_amount": 999}]})
    data = enrich_capital_flow(q, CODE, {})
    assert len(data["northbound_top10"]["records"]) == 1
    assert data["northbound_top10"]["observed_end"] == "2026-09-24"
    for field in ("northbound", "northbound_20d", "northbound_history"):
        assert field not in data
    assert not any(api in ("hk_hold", "moneyflow_hsgt") for api, _ in q.calls)


def test_reported_institutional_fund_ratios_use_latest_visible_version_and_no_fake_zero_quarter():
    q = Queries({"fund_portfolio": [fund(), fund(ann_date="20260820", stk_float_ratio=0.4),
        fund(ann_date="20260925", stk_float_ratio=99), fund(ts_code="000002.OF", stk_float_ratio=0),
        fund(ts_code="000003.OF", symbol="000001.SZ", stk_float_ratio=99),
        fund(end_date="20260331", stk_float_ratio=0.2, ann_date="20260420")]})
    data = enrich_capital_flow(q, CODE, {})
    history = data["institutional_history"]
    assert history["quarters"] == ["26Q1", "26Q2"]
    assert history["fund"] == [0.2, 0.4]
    assert "qfii" not in history and "shehui" not in history
    assert history["period_observations"][-1]["reported_fund_codes"] == 2
    assert all(params["period"] <= "20260924" and params["symbol"] == CODE
               for api, params in q.calls if api == "fund_portfolio")
    assert data["_field_provenance"]["institutional_history"]["origin"] == "derived"


def test_missing_ratio_and_future_actual_announcement_are_not_counted_as_zero():
    q = Queries({"fund_portfolio": [fund(stk_float_ratio=None), fund(ts_code="000002.OF", f_ann_date="20260925")]})
    data = enrich_capital_flow(q, CODE, {})
    assert "institutional_history" not in data
    assert len(data["institutional_fund_holdings"]) == 1
    missing = data["capital_flow_coverage"]["institutional_history"]["missing_fund_periods"]
    assert any(r["reason"] == "ratio_missing_or_ambiguous" for r in missing)


def test_stock_holders_and_custody_are_cutoff_bound_not_full_northbound():
    base = {"ts_code": CODE, "end_date": "20260630", "ann_date": "20260801", "holder_name": "香港中央结算有限公司", "hold_amount": 50}
    q = Queries({"top10_floatholders": [base, {**base, "ann_date": "20260925", "hold_amount": 999},
        {**base, "ts_code": "000001.SZ"}, {**base, "ann_date": None},
        {**base, "holder_name": "全国社保一零一", "hold_amount": 20}]})
    data = enrich_capital_flow(q, CODE, {})
    assert len(data["top10_float_holders"]) == 2
    assert data["northbound_custody_holdings"]["records"][0]["hold_amount"] == 50
    assert "northbound" not in data
    assert "institutional_history" not in data


def test_announced_future_unlock_is_allowed_but_share_count_is_not_cny_market_value():
    base = {"ts_code": CODE, "ann_date": "20260920", "float_date": "20261010", "float_share": 1_000_000,
            "holder_name": "甲", "share_type": "首发股"}
    q = Queries({"share_float": [base, {**base, "holder_name": "未来公告", "ann_date": "20260925"},
        {**base, "holder_name": "已解禁", "float_date": "20260923"},
        {**base, "holder_name": "别的股票", "ts_code": "000001.SZ"}]})
    data = enrich_capital_flow(q, CODE, {})
    assert len(data["unlock_announced_schedule"]) == 1
    assert data["unlock_announced_schedule"][0]["解禁股份数量"] == 1_000_000
    assert len(data["unlock_recent"]) == 1
    assert "unlock_schedule" not in data
    assert "amount" not in data["unlock_announced_schedule"][0]


def test_block_trade_keeps_stock_boundary_and_raw_amount_units():
    q = Queries({"block_trade": [{"ts_code": CODE, "trade_date": "20260924", "price": 10, "vol": 100, "amount": 1000},
                                {"ts_code": CODE, "trade_date": "20260925", "amount": 999}]})
    data = enrich_capital_flow(q, CODE, {})
    assert len(data["block_trades_recent"]) == 1
    assert data["block_trades_recent"][0]["amount"] == 1000
    assert data["block_trades_recent"][0]["volume_unit"] == "10000_shares"


def test_failures_do_not_replace_existing_data_or_create_zero_coverage():
    q = Queries({api: TimeoutError() for api in ("hsgt_top10", "fund_portfolio", "top10_floatholders", "share_float", "block_trade")})
    existing = {"main_20d": "+1.2亿"}
    data = enrich_capital_flow(q, CODE, existing)
    assert data["main_20d"] == "+1.2亿"
    assert existing == {"main_20d": "+1.2亿"}
    for key in ("institutional_history", "northbound", "unlock_recent", "block_trades_recent"):
        assert key not in data
    assert data["capital_flow_coverage"]["top10_float_holders"]["status"] == "request_failed"
    assert enrich_capital_flow(Queries({}), CODE, {}) == {}


def test_historical_adapter_delegates_to_shared_capital_routing():
    q = Queries({"hsgt_top10": [{"ts_code": CODE, "trade_date": "20260924", "rank": 1}]})
    with patch("research_system.adapters.vendors.tushare_signal_adapter.create_tushare_client") as create, \
         patch("research_system.adapters.vendors.tushare_dimension_router.DimensionQueries", return_value=q):
        data = TuShareCapitalFlowAdapter("test-token", source_id="tushare_proxy").get_capital_flow_snapshot(symbol=CODE, as_of_date=q.target)
    assert data["northbound_top10"]["records"][0]["rank"] == 1
    assert any(api == "hsgt_top10" for api, _ in q.calls)
    assert any(api == "fund_portfolio" for api, _ in q.calls)
    assert create.call_args.kwargs["source_id"] == "tushare_proxy"
