from copy import deepcopy
from datetime import date
import json

import pytest

from research_system.adapters.vendors.uzi_futures_inventory import (
    complete_futures_inventory_result, parse_99qh_receipts,
)
from research_system.adapters.tushare.commodity import collect_commodity_dimension
from research_system.adapters.vendors.uzi_inventory_policy import normalize_futures_inventory_result

TARGET = date(2026, 9, 24)
URL = "https://www.99qh.com/data/warehouseTrend?productId=1"


def html(**changes):
    data = {"product": {"code": "cu", "name": "铜", "qhExchangeName": "上海期货交易所", "stockUnit": "吨"},
            "list3Data": {"list": [{"date": "2026-09-25", "total": 999, "change": 1},
                                   {"date": "2026-09-24", "total": 16620, "change": -2468}]},
            "list1Data": {"list": [["2026-09-24", 16620, -2468, "110130"]]}, **changes}
    payload = {"props": {"pageProps": {"data": data}}}
    return '<h1>仓单走势</h1><table><th>仓单数量</th></table><script id="__NEXT_DATA__" type="application/json">'+json.dumps(payload)+'</script>'


def parsed(**changes):
    return parse_99qh_receipts(html(**changes), product="CU", target=TARGET, source_url=URL)


def base():
    return {"data": {"linked_contract": "铜", "contract_code": "CU0", "price_trend": "+8.6%"},
            "_pipeline": {"quality": "partial"}}


def test_explicit_99qh_receipt_table_is_bounded_and_deduplicated():
    detail = parsed()
    assert detail["trade_date"] == "2026-09-24"
    assert detail["records"] == [{"date": "2026-09-24", "total": 16620, "change": -2468}]
    output = complete_futures_inventory_result(base(), as_of_date=TARGET,
        collect=lambda *_a, **_k: (detail, {"provider_id": "99qh.inventory", "status": "available"}))
    assert output["data"]["inventory_detail"]["quantity"] == 16620
    assert output["data"]["inventory_detail"]["inventory_subtotal"] is None
    assert output["field_sources"]["inventory"]["provider"] == "99qh.inventory"
    assert output["_pipeline"]["quality"] == "complete"
    assert len(output["field_sources"]["inventory"]["response_sha256"]) == 64


@pytest.mark.parametrize("fault", ["wrong_product", "wrong_unit", "future_only", "stale_only", "ambiguous_quantity", "missing_quantity", "zero"])
def test_99qh_fallback_checks_dates_units_quantity_and_valid_zero(fault):
    changes = {}
    if fault in {"wrong_product", "wrong_unit"}:
        changes["product"] = {"code": "au" if fault == "wrong_product" else "cu",
            "qhExchangeName": "上海期货交易所", "stockUnit": "千克" if fault == "wrong_unit" else "吨"}
        with pytest.raises(ValueError): parsed(**changes)
        return
    row = {"date": "2026-09-24", "total": 0 if fault == "zero" else 16620}
    if fault in {"future_only", "stale_only"}:
        row["date"] = "2026-09-25" if fault == "future_only" else "2025-09-24"
    elif fault == "missing_quantity":
        row["total"] = None
    rows = [row]
    if fault == "ambiguous_quantity": rows.append({**row, "total": 20000})
    detail = parsed(list3Data={"list": rows}, list1Data={"list": []})
    if fault in {"future_only", "stale_only"}:
        assert detail is None
        return
    output = complete_futures_inventory_result(base(), as_of_date=TARGET,
        collect=lambda *_a, **_k: (detail, {"status": "available"}))
    assert (output["data"]["inventory_status"]["status"] == "observed") == (fault == "zero")


def test_generic_stock_page_is_not_accepted_as_registered_inventory():
    with pytest.raises(ValueError):
        parse_99qh_receipts(html().replace("仓单走势", "库存走势").replace("仓单数量", "库存"),
                           product="CU", target=TARGET, source_url=URL)


def test_higher_source_success_skips_99_and_failure_is_not_retried_after_merge():
    data = base(); data["data"]["inventory_detail"] = parsed()
    data = normalize_futures_inventory_result(data, as_of_date=TARGET)
    def forbidden(*_a, **_k): pytest.fail("99 was queried again")
    assert complete_futures_inventory_result(data, as_of_date=TARGET, collect=forbidden) is data
    original = base()
    output = complete_futures_inventory_result(original, as_of_date=TARGET,
        collect=lambda *_a, **_k: (None, {"status": "no_data"}))
    assert complete_futures_inventory_result(output, as_of_date=TARGET, collect=forbidden) == output
    assert original == base()


@pytest.mark.parametrize("historical", [False, True])
def test_futures_restores_candidate_fallback_when_first_material_has_no_data(historical):
    class Queries:
        target = TARGET
        calls = []
        def rows(self, api, **params):
            self.calls.append((api, params))
            if api == "fut_daily": return [{"ts_code": "AU.SHF", "trade_date": "20260923", "close": 10},
                                           {"ts_code": "AU.SHF", "trade_date": "20260924", "close": 12}]
            return []
    deps = {"0_basic": {"data": {"industry": "半导体"},
                       "_pit_context": {"safe": True, "requested_as_of_date": TARGET.isoformat()}},
            "8_materials": {"data": {"materials_detail": [{"name": "铜", "code": "CU0"}, {"name": "黄金", "code": "AU0"}]}}}
    q = Queries()
    output = collect_commodity_dimension("9_futures", q, "002371.SZ", deps, historical)
    assert output["linked_contract"] == "黄金"
    assert output["contract_code"] == "AU0"
    assert output["price_trend"] == output["contract_trend"] == "区间 +20.0%"
    assert output["price_history_60d"] == [10, 12]
    assert [p["ts_code"] for api, p in q.calls if api == "fut_daily"] == ["CU.SHF", "AU.SHF"]
    assert "inventory" not in output


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("extra,expected", [
    ([], None),
    ([{"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}], None),
    ([{"ts_code": "CU.SHF", "trade_date": "20260923", "close": None}], None),
    ([{"ts_code": "CU.SHF", "trade_date": "20260923", "close": 0}], None),
    ([{"ts_code": "CU.SHF", "trade_date": "20260925", "close": 100}], None),
    ([{"ts_code": "CU.SHF", "trade_date": "20260923", "close": 110}], "区间 +0.0%"),
])
def test_futures_requires_two_observed_days_and_preserves_real_zero(historical, extra, expected):
    class Queries:
        target = TARGET
        def rows(self, api, **params):
            if api == "fut_daily":
                return [*extra, {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}]
            return []
    deps = {"0_basic": {"data": {"industry": "半导体"},
                       "_pit_context": {"safe": True, "requested_as_of_date": TARGET.isoformat()}}}
    output = collect_commodity_dimension("9_futures", Queries(), "002371.SZ", deps, historical)
    assert output["price_trend"] == output["contract_trend"] == expected
    assert output["linked_contract"] == "铜"
    assert output["latest_price"] == 110
    assert output["price_history_dates_60d"] == (
        ["2026-09-23", "2026-09-24"] if expected is not None else ["2026-09-24"])


def test_router_stock_priority_does_not_query_official_after_complete_proxy(monkeypatch):
    import research_system.adapters.vendors.tushare_dimension_router as router
    from research_system.adapters.tushare import session
    from research_system.runtime.platform.settings import Settings
    calls = []
    class Client:
        def __init__(self, source_id): self.source_id = source_id
        def query(self, api, **params):
            calls.append((self.source_id, api))
            if api == "fut_daily": return [{"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
                                           {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}]
            if api == "fut_inv_weekly": return [{"ts_code": "CU", "trade_date": "20260924", "exchange": "SHFE",
                "warehouse": "总计", "cur_total": 200, "cur_futures": 100, "unit": "吨"}]
            return []
    monkeypatch.setattr(router, "create_tushare_client", lambda *_a, source_id, **_k: Client(source_id))
    monkeypatch.setattr(session, "frame_records", lambda value: value)
    settings = Settings.from_env().model_copy(update={"tushare_proxy_token": "proxy-test", "tushare_token": "official-test"})
    deps = {"0_basic": {"data": {"industry": "半导体"}, "_pit_context": {"safe": True, "requested_as_of_date": TARGET.isoformat()}}}
    output = router.collect_preferred_dimension("9_futures", "002371.SZ", settings=settings, dependencies=deps, as_of_date=TARGET)
    assert output["data"]["inventory_detail"]["quantity"] == 100
    assert not any(source == "tushare" for source, _ in calls)


def test_official_inventory_replaces_failed_proxy_observation_atomically(monkeypatch):
    import research_system.adapters.vendors.tushare_dimension_router as router
    from research_system.adapters.tushare import session
    from research_system.runtime.platform.settings import Settings
    calls = []
    class Client:
        def __init__(self, source_id): self.source_id = source_id
        def query(self, api, **params):
            calls.append((self.source_id, api))
            if api == "fut_daily": return [{"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
                                           {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}]
            if api == "fut_inv_weekly":
                proxy = self.source_id == "tushare_proxy"
                return [{"ts_code": "CU", "trade_date": "20260924" if proxy else "20260918", "exchange": "SHFE",
                    "warehouse": "总计", "cur_total": 200, "cur_futures": None if proxy else 120, "unit": "吨"}]
            return []
    monkeypatch.setattr(router, "create_tushare_client", lambda *_a, source_id, **_k: Client(source_id))
    monkeypatch.setattr(session, "frame_records", lambda value: value)
    settings = Settings.from_env().model_copy(update={"tushare_proxy_token": "proxy-test", "tushare_token": "official-test"})
    deps = {"0_basic": {"data": {"industry": "半导体"}, "_pit_context": {"safe": True, "requested_as_of_date": TARGET.isoformat()}}}
    output = router.collect_preferred_dimension("9_futures", "002371.SZ", settings=settings, dependencies=deps, as_of_date=TARGET)
    output = normalize_futures_inventory_result(output, as_of_date=TARGET)
    detail = output["data"]["inventory_detail"]
    assert detail["quantity"] == 120
    assert detail["trade_date"] == "2026-09-18"
    assert detail["provider"] == "tushare_futures"
    assert output["field_sources"]["inventory"]["provider"] == "tushare_futures"
    assert ("tushare", "fut_daily") in calls
