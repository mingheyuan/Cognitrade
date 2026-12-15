from copy import deepcopy
from datetime import date, timedelta
from time import monotonic
from unittest.mock import patch

import pytest

from research_system.adapters.tushare.lhb import collect_lhb, TuShareLHBAdapter


CODE = "002371.SZ"
TARGET = date(2026, 9, 24)


class Queries:
    def __init__(self, responses=None, target=TARGET):
        self.target, self.responses, self.calls = target, responses or {}, []
        self.deadline = monotonic() + 22

    def rows(self, api, **params):
        self.calls.append((api, params))
        if api == "trade_cal" and api not in self.responses:
            start = self.target - timedelta(days=29)
            return [{"cal_date": (start + timedelta(days=i)).strftime("%Y%m%d"),
                     "is_open": int(i >= 28)} for i in range(30)]
        answer = self.responses.get(api, [])
        if callable(answer):
            answer = answer(params)
        if isinstance(answer, Exception):
            raise answer
        return deepcopy(answer)


def listed(params):
    if params["trade_date"] == "20260924":
        return [{"ts_code": CODE, "trade_date": "20260924", "reason": "日涨幅", "l_buy": 100, "l_sell": 30}]
    return []


def seat(name="机构专用", buy=100, sell=30, **extra):
    return {"ts_code": CODE, "trade_date": "20260924", "exalter": name,
            "buy": buy, "sell": sell, "side": 1, **extra}


def test_verified_empty_requires_calendar_and_every_open_day_succeed():
    q = Queries()
    data = collect_lhb(q, CODE)
    assert data["observation_status"] == "verified_empty"
    assert data["lhb_count_30d"] == 0
    assert data["lhb_query_coverage"]["start"] == (TARGET - timedelta(days=29)).isoformat()
    calls = [p for api, p in q.calls if api == "top_list"]
    assert calls == [{"ts_code": CODE, "trade_date": "20260924"},
                     {"ts_code": CODE, "trade_date": "20260923"}]
    assert all("start_date" not in p and "end_date" not in p for p in calls)


@pytest.mark.parametrize("responses", [
    {"trade_cal": []},
    {"trade_cal": TimeoutError()},
    {"top_list": lambda p: TimeoutError() if p["trade_date"] == "20260923" else []},
])
def test_missing_calendar_and_timeout_are_not_verified_empty(responses):
    with pytest.raises(ValueError, match="could not be verified"):
        collect_lhb(Queries(responses), CODE)


def test_today_empty_is_still_potentially_unpublished():
    with pytest.raises(ValueError, match="could not be verified"):
        collect_lhb(Queries(target=date.today()), CODE)


def test_real_seats_deduplicate_sides_and_split_using_native_rule():
    q = Queries({"top_list": listed, "top_inst": [seat(), seat(side=0), seat("某证券营业部", 70, 0),
        seat(ts_code="000001.SZ", buy=999), seat(trade_date="20260925", buy=999)],
        "hm_detail": [{"ts_code": CODE, "trade_date": "20260924", "hm_name": "游资甲", "hm_orgs": "某证券营业部"},
                      {"ts_code": CODE, "trade_date": "20260925", "hm_name": "未来游资"}]})
    data = collect_lhb(q, CODE)
    assert data["lhb_count_30d"] == 1
    assert data["lhb_listing_days_30d"] == 1
    assert data["lhb_records"][0]["营业部名称"] == "机构专用"
    assert data["inst_vs_youzi"]["institutional_net"] == 70
    assert data["inst_vs_youzi"]["youzi_buy"] == 0
    assert data["inst_vs_youzi"]["unclassified_buy"] == 70
    assert len(data["buy_detail"]) == 1 and len(data["sell_detail"]) == 2
    assert len(data["lhb_records"]) == 3
    assert data["lhb_query_coverage"]["seat_selection"] == "buy_and_sell"
    assert data["matched_youzi"] == []
    assert data["_field_provenance"]["inst_vs_youzi"]["origin"] == "derived"
    assert data["_field_provenance"]["matched_youzi"]["source_interface"] == "top_inst"


def test_overlapping_listing_reason_amounts_do_not_double_count_aggregate():
    data = collect_lhb(Queries({"top_list": listed, "top_inst": [seat(buy=100, side=0, reason="理由甲"), seat(buy=200, reason="理由乙")]}), CODE)
    assert len(data["lhb_records"]) == 2
    assert data["lhb_query_coverage"]["overlapping_seat_amounts"] is True
    assert "inst_vs_youzi" not in data


def test_missing_seat_amount_does_not_become_zero_and_listing_rows_are_not_seats():
    data = collect_lhb(Queries({"top_list": listed, "top_inst": [seat(buy=None)]}), CODE)
    assert "买入金额" not in data["lhb_records"][0]
    assert "inst_vs_youzi" not in data
    data = collect_lhb(Queries({"top_list": listed, "top_inst": TimeoutError()}), CODE)
    assert data["lhb_statistics"]
    assert "lhb_records" not in data
    assert data["lhb_count_30d"] == 1


def test_partial_nonempty_stays_observed_but_window_not_complete():
    q = Queries({"top_list": lambda p: listed(p) if p["trade_date"] == "20260924" else TimeoutError(),
                 "top_inst": [seat()]})
    data = collect_lhb(q, CODE)
    assert data["observation_status"] == "partial_non_empty"
    assert data["lhb_query_coverage"]["listing_queries_complete"] is False
    assert data["lhb_records"]
    assert "lhb_count_30d" not in data and "inst_vs_youzi" not in data


def test_buy_and_sell_inputs_keep_both_lists_and_anonymous_institutions():
    rows = [seat("深股通专用", 1000, 1200, side=0, reason="日跌幅"),
            seat("深股通专用", 1000, 1200, side=1, reason="日跌幅"),
            seat("机构专用", 200, 100, side=0, reason="日跌幅"),
            seat("机构专用", 0, 300, side=1, reason="日跌幅"),
            seat("机构专用", 0, 400, side=1, reason="日跌幅")]
    data = collect_lhb(Queries({"top_list": listed, "top_inst": rows}), CODE)
    assert data["lhb_unique_seat_count"] == 4
    assert data["lhb_count_30d"] == 1
    assert len(data["lhb_records"]) == 5
    assert data["lhb_query_coverage"]["overlapping_seat_amounts"] is False
    assert data["inst_vs_youzi"] == {"institutional_buy": 200, "institutional_sell": 800,
        "institutional_net": -600, "youzi_buy": 0, "youzi_sell": 0, "youzi_net": 0,
        "unclassified_buy": 1000, "unclassified_sell": 1200, "unclassified_net": -200}


def test_adapter_entrypoint_uses_daily_collection_and_chosen_client():
    q = Queries()
    with patch("research_system.adapters.tushare.lhb.create_tushare_client") as create, \
         patch("research_system.adapters.vendors.tushare_dimension_router.DimensionQueries", return_value=q) as query:
        data = TuShareLHBAdapter("test-token", endpoint="https://example.invalid", source_id="tushare_proxy").get_lhb_snapshot(symbol=CODE, as_of_date=TARGET)
    assert data["observation_status"] == "verified_empty"
    assert create.call_args.kwargs["source_id"] == "tushare_proxy"
    query.assert_called_once_with(create.return_value, TARGET)


def test_adapter_partial_window_raises_for_both_native_and_skill_fallback():
    q = Queries({"top_list": lambda p: listed(p) if p["trade_date"] == "20260924" else TimeoutError(),
                 "top_inst": [seat()]})
    with (
        patch("research_system.adapters.tushare.lhb.create_tushare_client"),
        patch("research_system.adapters.vendors.tushare_dimension_router.DimensionQueries", return_value=q),
        pytest.raises(ValueError, match="coverage is incomplete"),
    ):
        TuShareLHBAdapter("test-token").get_lhb_snapshot(symbol=CODE, as_of_date=TARGET)


def test_multiple_reasons_and_ten_seats_still_count_one_listing_day():
    q = Queries({"top_list": lambda p: listed(p) * 2,
                 "top_inst": [seat(buy=i, sell=i + 1, side=side) for side in (0, 1) for i in range(5)]})
    data = collect_lhb(q, CODE)
    assert data["lhb_count_30d"] == 1
    assert len(data["lhb_records"]) == 10
    assert data["lhb_unique_seat_count"] == 5


def test_sell_only_response_cannot_claim_both_list_coverage():
    data = collect_lhb(Queries({"top_list": listed, "top_inst": [seat()]}), CODE)
    assert data["lhb_count_30d"] == 1  # Date proof remains valid independently.
    assert data["lhb_query_coverage"]["seat_queries_complete"] is False
    assert "inst_vs_youzi" not in data
