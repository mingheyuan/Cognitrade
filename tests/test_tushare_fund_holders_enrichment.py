from copy import deepcopy
from datetime import date, timedelta
from time import monotonic

import pytest

from research_system.adapters.vendors.tushare_fund_holders_enrichment import enrich_fund_holders

DAY = date(2026, 9, 24)


class Queries:
    def __init__(self, responses=None):
        self.target = DAY
        self.deadline = monotonic() + 30
        self.responses = responses or {}
        self.errors, self.calls = [], []

    def rows(self, api, **params):
        self.calls.append((api, params))
        value = self.responses.get(api, [])
        if isinstance(value, Exception):
            raise value
        return value(params) if callable(value) else deepcopy(value)


def holdings(count=4, *, dated_names=False):
    rows, funds, basic = [], [], []
    for i in range(count):
        code = f"{i + 1:06d}.OF"
        name = "股票指数ETF" if i == 0 else f"主动精选{i}"
        rows.append({"ts_code": code, "symbol": "002371.SZ", "end_date": "20260630", "ann_date": "20260720",
                     **({"fund_name": name} if dated_names else {})})
        funds.append({"fund_code": code, "position_pct": count - i, "holding_value": i * 10000})
        basic.append({"ts_code": code, "name": name, "fund_type": "混合型", "found_date": "20200101"})
    return {"total_funds_holding": count, "funds": funds, "fund_portfolio_raw": rows}, basic


def nav(code, values=None):
    values = values or [1, 1.05, 1.1, 1.2, 1.15, 1.1, 1.3, 1.25, 1.2, 1.3, 1.4, 1.5]
    return [{"ts_code": code, "nav_date": (DAY - timedelta(days=30 - i)).strftime("%Y%m%d"),
             "ann_date": (DAY - timedelta(days=29 - i)).strftime("%Y%m%d"), "accum_nav": value}
            for i, value in enumerate(values)]


def test_native_active_screen_position_order_and_planned_vs_success_counts(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "2")
    data, basic = holdings()
    q = Queries({"fund_basic": basic, "fund_nav": lambda p: nav(p["ts_code"]) if p["ts_code"] == "000002.OF" else []})
    before = deepcopy(data)
    result = enrich_fund_holders(q, "002371.SZ", data, historical=False)
    assert data == before
    assert result["total_funds_holding"] == 4
    assert result["active_funds_count"] == 3
    assert result["passive_funds_filtered"] == 1
    assert result["full_stats_count"] == 2
    assert result["stats_success_count"] == 1
    assert result["lite_count"] == 1  # native excludes a selected-but-failed full row
    assert [p["ts_code"] for api, p in q.calls if api == "fund_nav"] == ["000002.OF", "000003.OF"]
    assert result["fund_managers"][0]["return_5y"] == 50.0
    assert result["fund_managers"][0]["annualized_5y"] == 125.0
    assert result["fund_managers"][0]["max_drawdown"] == -8.3
    assert result["fund_managers"][0]["nav_history"][0] == 1.0
    assert result["fund_managers"][1]["return_5y"] is None
    assert result["fund_managers"][1]["_row_type"] == "lite"
    assert all(row["peer_rank_pct"] is None and row["rank_in_fund"] is None for row in result["fund_managers"])
    assert result["_field_provenance"]["fund_managers[].sharpe"]["origin"] == "derived"


def test_unknown_names_never_default_to_active(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "0")
    data, basic = holdings()
    q = Queries({"fund_basic": basic[:2]})
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["active_funds_count"] == 1
    assert result["passive_funds_filtered"] == 1
    assert result["fund_classification"]["known_count"] == 2
    assert result["fund_classification"]["unknown_count"] == 2
    assert result["fund_classification"]["unmatched_name_count"] == 2
    assert result["fund_classification"]["unmatched_name_codes"] == ["000003.OF", "000004.OF"]
    assert result["active_funds_count_basis"] == "按当前名称筛选"
    assert "未匹配名称：2 条" in result["active_funds_count_note"]
    assert len(result["fund_managers"]) == 1
    assert result["full_stats_count"] == 0
    assert not any(api in {"fund_nav", "fund_manager"} for api, _ in q.calls)


def test_historical_current_names_yield_count_with_separate_time_limitation(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    q = Queries({"fund_basic": basic, "fund_nav": lambda p: nav(p["ts_code"])})
    result = enrich_fund_holders(q, "002371.SZ", data, historical=True)
    assert result["active_funds_count"] == 3
    assert result["passive_funds_filtered"] == 1
    assert result["active_funds_count_basis"] == "按当前名称筛选"
    assert result["fund_classification"]["known_count"] == 4
    assert result["fund_classification"]["unknown_count"] == 0
    assert result["fund_classification"]["unmatched_name_count"] == 0
    assert result["fund_classification"]["historical_name_unverified_count"] == 4
    assert "未确认这些基金在历史截止日的名称是否相同" in result["fund_classification"]["limitation"]
    assert result["_field_provenance"]["active_funds_count"]["source_fields"] == ["fund_basic.name"]
    assert result["fund_managers"][0]["classification_vintage"] == "current_lookup"
    assert result["stats_success_count"] == 1


def test_dated_holdings_names_can_classify_historical_count(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "0")
    data, _ = holdings(dated_names=True)
    q = Queries({"fund_basic": PermissionError("no basic permissions")})
    result = enrich_fund_holders(q, "002371.SZ", data, historical=True)
    assert result["active_funds_count"] == 3
    assert result["passive_funds_filtered"] == 1
    assert all(row["classification_vintage"] == "dated_holding" for row in result["fund_managers"])
    assert result["active_funds_count_basis"] == "按截止日前披露名称筛选"
    assert result["fund_classification"]["historical_name_unverified_count"] == 0
    assert result["fund_classification"]["limitation"] is None


def test_historical_missing_names_are_separate_from_current_name_evidence(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "0")
    data, basic = holdings()
    result = enrich_fund_holders(Queries({"fund_basic": basic[:2]}), "002371.SZ", data, historical=True)
    assert result["active_funds_count"] == len(result["fund_managers"]) == 1
    assert result["fund_classification"]["unmatched_name_count"] == 2
    assert result["fund_classification"]["historical_name_unverified_count"] == 2
    assert "未匹配名称：2 条" in result["active_funds_count_note"]
    assert "使用当前名称" in result["active_funds_count_note"]


def test_mixed_dated_and_current_names_disclose_actual_count_basis(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "0")
    data, basic = holdings()
    data["fund_portfolio_raw"][1]["fund_name"] = "历史精选"
    result = enrich_fund_holders(Queries({"fund_basic": basic}), "002371.SZ", data, historical=True)
    assert result["active_funds_count"] == 3
    assert result["active_funds_count_basis"] == "按已取得名称筛选（含当前名称）"
    assert result["fund_classification"]["dated_name_count"] == 1
    assert result["fund_classification"]["historical_name_unverified_count"] == 3
    assert result["_field_provenance"]["active_funds_count"]["source_fields"] == ["fund_portfolio.fund_name", "fund_basic.name"]


def test_manager_disclosure_and_tenure_filter_keeps_multiple_names(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    current = {"ts_code": "000002.OF", "ann_date": "20260901", "begin_date": "20260831"}
    q = Queries({"fund_basic": basic, "fund_manager": [
        {**current, "name": "经理甲"},
        {**current, "name": "经理乙", "end_date": "20261208"},
        {**current, "name": "未来发布", "ann_date": "20260925"},
        {**current, "name": "未来上任", "begin_date": "20260925"},
        {**current, "name": "已离任", "end_date": "20260924"},
        {**current, "name": "日期未知", "ann_date": None},
    ]})
    result = enrich_fund_holders(q, "002371.SZ", data, historical=True)
    row = result["fund_managers"][0]
    assert row["manager_names"] == ["经理甲", "经理乙"]
    assert row["name"] == "经理甲、经理乙"
    assert len(row["manager_tenures"]) == 2
    assert all(item.get("end_date") is None for item in row["manager_tenures"])
    assert all(item.get("end_date") is None for item in result["fund_manager_disclosures"]["000002.OF"])
    assert [params["ts_code"] for api, params in q.calls if api == "fund_manager"] == ["000002.OF"]


def test_nav_requires_accum_nav_and_both_visible_dates(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    samples = nav("000002.OF")
    samples[-1].update(nav_date="20260924", ann_date="20260924")
    samples += [
        {"ts_code": "000002.OF", "nav_date": "20260923", "ann_date": "20260925", "accum_nav": 999},
        {"ts_code": "000002.OF", "nav_date": "20260925", "ann_date": "20260924", "accum_nav": 999},
        {"ts_code": "000002.OF", "nav_date": "20260923", "accum_nav": 999},
        {"ts_code": "000002.OF", "nav_date": "20260923", "ann_date": "20260924", "unit_nav": 999},
    ]
    q = Queries({"fund_basic": basic, "fund_nav": samples})
    result = enrich_fund_holders(q, "002371.SZ", data, historical=True)
    assert result["fund_managers"][0]["return_5y"] == 50.0
    assert len(result["fund_nav_evidence"]["000002.OF"]) == 12
    assert result["fund_nav_evidence"]["000002.OF"][-1]["nav_date"] == "20260924"
    assert result["fund_nav_evidence"]["000002.OF"][-1]["ann_date"] == "20260924"


def test_current_name_count_keeps_holding_announcement_and_period_cutoff(monkeypatch):
    from research_system.adapters.vendors.tushare_dimension_router import (
        collect_fund_holders,
    )

    monkeypatch.setenv("UZI_FUND_STATS_TOP", "0")
    common = {"symbol": "002371.SZ", "end_date": "20260630", "ann_date": "20260720", "mkv": 100}
    rows = [
        {**common, "ts_code": "000001.OF"},
        {**common, "ts_code": "000002.OF", "ann_date": "20260925"},
        {**common, "ts_code": "000003.OF", "end_date": "20260930"},
        {**common, "ts_code": "000004.OF", "ann_date": None},
        {**common, "ts_code": "000005.OF", "ann_date": "20260924"},
    ]
    q = Queries({"fund_portfolio": rows,
                 "fund_basic": [{"ts_code": row["ts_code"], "name": "主动精选"} for row in rows]})
    result = collect_fund_holders(q, "002371.SZ", historical=True)
    assert result["total_funds_holding"] == result["active_funds_count"] == 2
    assert {row["ts_code"] for row in result["fund_managers"]} == {"000001.OF", "000005.OF"}
    assert result["fund_classification"]["unmatched_name_count"] == 0
    assert result["fund_classification"]["historical_name_unverified_count"] == 2


def test_large_universe_only_top_native_n_get_nav(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "20")
    data, basic = holdings(2271)
    q = Queries({"fund_basic": basic})
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["active_funds_count"] == 2270
    assert len(result["fund_managers"]) == 2270
    assert len([1 for api, _ in q.calls if api == "fund_basic"]) == 1
    assert len([1 for api, _ in q.calls if api == "fund_manager"]) == 1
    assert len([1 for api, _ in q.calls if api == "fund_nav"]) == 20
    assert result["full_stats_count"] == 20 and result["stats_success_count"] == 0


def test_timeout_after_classification_retains_holdings_and_counts(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "20")
    data, basic = holdings()
    q = Queries({"fund_basic": basic})
    def manager(_params):
        q.deadline = monotonic() - 1
        raise TimeoutError("credential-must-not-appear")
    q.responses["fund_manager"] = manager
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["funds"] == data["funds"]
    assert result["active_funds_count"] == 3
    assert result["full_stats_count"] == 3 and result["stats_success_count"] == 0
    assert not any(api == "fund_nav" for api, _ in q.calls)
    assert "credential-must-not-appear" not in repr(q.errors) + repr(result)


def test_unavailable_basic_metadata_cannot_destroy_existing_holdings():
    data, _ = holdings()
    q = Queries({"fund_basic": PermissionError("test-secret")})
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["funds"] == data["funds"]
    assert result["total_funds_holding"] == 4
    assert "active_funds_count" not in result
    assert result["fund_classification"]["unmatched_name_count"] == 4
    assert result["fund_classification"]["historical_name_unverified_count"] == 0
    assert "fund_managers" not in result
    assert "test-secret" not in repr(result) + repr(q.errors)


def test_fewer_than_ten_nav_points_stays_lite(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    q = Queries({"fund_basic": basic, "fund_nav": nav("000002.OF", [1.0] * 9)})
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["fund_managers"][0]["return_5y"] is None
    assert result["stats_success_count"] == 0


def test_keyed_details_fill_nav_after_priority_merge_without_scope_or_order_change(monkeypatch):
    from research_system.adapters.vendors.tushare_dimension_router import (
        merge_dimension_fields,
    )
    from research_system.adapters.vendors.tushare_fund_holders_enrichment import (
        finalize_fund_holders,
    )

    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    primary = enrich_fund_holders(Queries({"fund_basic": basic}), "002371.SZ", data)
    secondary = enrich_fund_holders(Queries({"fund_basic": basic, "fund_nav": lambda p: nav(p["ts_code"])}), "002371.SZ", data)
    primary_order = [row["fund_code"] for row in primary["fund_managers"]]
    secondary["fund_details_by_code"]["999999.OF"] = {"fund_code": "999999", "return_5y": 999}
    merged = merge_dimension_fields(primary, secondary)
    before = deepcopy(merged)
    result = finalize_fund_holders(merged)
    assert merged == before
    assert [row["fund_code"] for row in result["fund_managers"]] == primary_order
    assert result["fund_managers"][0]["return_5y"] == 50.0
    assert result["fund_managers"][0]["_row_type"] == "full"
    assert "_stats_note" not in result["fund_managers"][0]
    assert result["stats_success_count"] == 1
    assert result["full_stats_count"] == 1
    assert result["fund_managers"][0]["position_pct"] == primary["fund_managers"][0]["position_pct"]


def test_all_named_passive_funds_have_real_zero_active_count(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "20")
    data, basic = holdings(1)
    q = Queries({"fund_basic": basic})
    result = enrich_fund_holders(q, "002371.SZ", data)
    assert result["active_funds_count"] == 0
    assert result["full_stats_count"] == 0
    assert result["stats_success_count"] == 0
    assert result["fund_managers"] == []
    assert [api for api, _ in q.calls] == ["fund_basic"]


def test_missing_portfolio_evidence_has_no_invented_holding_trend(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    result = enrich_fund_holders(Queries({"fund_basic": basic}), "002371.SZ", data)
    assert all(row["position_trend"] is None for row in result["fund_managers"])
    assert all("position_trend" in row["holding_detail_gaps"] for row in result["fund_managers"])


def test_disclosed_portfolio_rank_adjacent_trend_and_consecutive_lower_bound(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    code = "000002.OF"
    def row(period, symbol, value, ratio, ann):
        return {"ts_code": code, "end_date": period, "symbol": symbol, "mkv": value,
                "stk_float_ratio": ratio, "ann_date": ann}
    portfolio = [row("20260630", "002371.SZ", 200, 0.5, "20260720"),
                 row("20260630", "000001.SZ", 300, 0.2, "20260720"),
                 row("20260630", "000002.SZ", 200, 0.1, "20260720"),
                 row("20260331", "002371.SZ", 100, 0.3, "20260420"),
                 row("20251231", "002371.SZ", 80, 0.2, "20260320"),
                 row("20260630", "002371.SZ", 999, 9, "20261020")]
    q = Queries({"fund_basic": basic, "fund_portfolio": portfolio})
    result = enrich_fund_holders(q, "002371.SZ", data, historical=True)
    detail = result["fund_details_by_code"][code]
    assert detail["rank_in_fund"] == 2
    assert detail["holding_quarters"] == 3
    assert "lower bound" in detail["holding_quarters_basis"]
    assert detail["position_trend"] == "加仓"
    assert not detail["holding_detail_gaps"]
    assert [p["ts_code"] for api, p in q.calls if api == "fund_portfolio"] == [code]
    assert len(result["fund_portfolio_history_evidence"][code]) == 5


def test_single_quarter_does_not_assert_new_position_or_trend(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    source = {"fund_basic": basic, "fund_portfolio": [{"ts_code": "000002.OF", "end_date": "20260630", "ann_date": "20260720",
                                                      "symbol": "002371.SZ", "mkv": 20, "stk_float_ratio": 0.5}]}
    result = enrich_fund_holders(Queries(source), "002371.SZ", data)
    detail = result["fund_details_by_code"]["000002.OF"]
    assert detail["holding_quarters"] == 1
    assert detail["position_trend"] is None
    assert "position_trend" in detail["holding_detail_gaps"]


def test_incomplete_same_period_market_values_cannot_create_rank(monkeypatch):
    monkeypatch.setenv("UZI_FUND_STATS_TOP", "1")
    data, basic = holdings()
    common = {"ts_code": "000002.OF", "end_date": "20260630", "ann_date": "20260720"}
    source = {"fund_basic": basic, "fund_portfolio": [{**common, "symbol": "002371.SZ", "mkv": 20}, {**common, "symbol": "000001.SZ", "mkv": None}]}
    detail = enrich_fund_holders(Queries(source), "002371.SZ", data)["fund_details_by_code"]["000002.OF"]
    assert detail["rank_in_fund"] is None
    assert "rank_in_fund" in detail["holding_detail_gaps"]


def test_finalizer_clears_only_gaps_filled_by_lower_source():
    from research_system.adapters.vendors.tushare_fund_holders_enrichment import finalize_fund_holders
    row = {"ts_code": "000001.OF", "fund_code": "000001", "position_trend": None,
           "holding_detail_gaps": {"position_trend": "not observed", "rank_in_fund": "not observed"}}
    result = finalize_fund_holders({"fund_managers": [row], "fund_details_by_code": {"000001.OF": {"position_trend": "持平"}}})
    assert result["fund_managers"][0]["holding_detail_gaps"] == {"rank_in_fund": "not observed"}
    assert row["position_trend"] is None
