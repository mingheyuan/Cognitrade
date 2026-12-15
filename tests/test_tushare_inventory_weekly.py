from copy import deepcopy
from datetime import date

from research_system.adapters.vendors.tushare_commodity_adapter import (
    collect_commodity_dimension,
    fetch_weekly_inventory,
)


class Queries:
    target = date(2026, 9, 24)

    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def rows(self, api, **params):
        self.calls.append((api, params))
        return deepcopy(self.responses.get(api, []))


def row(**changes):
    return {"ts_code": "CU", "trade_date": "20260918", "exchange": "SHFE", "warehouse": "总计",
            "cur_total": 100, "cur_futures": 60, "unit": "吨", **changes}


def test_inventory_uses_reported_total_without_adding_subtotals_and_future():
    q = Queries({"fut_inv_weekly": [row(), row(warehouse="合计", cur_total=90),
                                   row(warehouse="仓库甲", cur_total=80),
                                   row(trade_date="20260925", cur_total=999), row(ts_code="ZN", cur_total=999)]})
    data = fetch_weekly_inventory(q, "CU", "SHF")
    assert data["inventory"] == "2026-09-18 上期所仓单对应库存 60吨"
    assert data["inventory_detail"]["quantity"] == 60
    assert data["inventory_detail"]["inventory_subtotal"] == 100
    assert len(data["inventory_detail"]["records"]) == 3
    assert data["_field_provenance"]["inventory"]["source_interface"] == "fut_inv_weekly"
    assert q.calls[0][1]["ts_code"] == "CU"
    assert not any(api == "fut_wsr" for api, _ in q.calls)


def test_missing_or_ambiguous_total_does_not_claim_inventory_complete():
    for rows in ([row(warehouse="合计")], [row(), row(grade="另一品级", cur_total=200)],
                 [row(unit="")], [row(cur_futures=None)], [row(cur_futures=-1)]):
        data = fetch_weekly_inventory(Queries({"fut_inv_weekly": rows}), "CU", "SHF")
        assert "inventory" not in data
        assert data["inventory_detail"]["missing_reason"]


def test_zero_is_observed_inventory_and_non_shfe_does_not_call_unsupported_api():
    data = fetch_weekly_inventory(Queries({"fut_inv_weekly": [row(cur_total=0, cur_futures=0)]}), "CU", "SHF")
    assert data["inventory_detail"]["quantity"] == 0
    q = Queries({})
    assert fetch_weekly_inventory(q, "I", "DCE") == {}
    assert not q.calls


def test_inventory_still_available_when_price_is_missing():
    q = Queries({"fut_inv_weekly": [row()]})
    deps = {"0_basic": {"data": {"industry": "半导体"}, "_pit_context": {
        "safe": True, "requested_as_of_date": "2026-09-24"}}}
    data = collect_commodity_dimension("9_futures", q, "002371.SZ", deps, True)
    assert data["inventory_detail"]["quantity"] == 60
    assert "price_history_60d" not in data
