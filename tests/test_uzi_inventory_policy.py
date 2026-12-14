from copy import deepcopy
from datetime import date

import pytest

from research_system.adapters.vendors.uzi_inventory_policy import (
    BASIS, POLICY_VERSION, normalize_futures_inventory_result,
)

TARGET = date(2026, 9, 24)


@pytest.fixture(autouse=True)
def no_live_network(monkeypatch):
    import research_system.adapters.vendors.uzi_futures_inventory as fallback
    monkeypatch.setattr(fallback, "collect_99qh_receipts", lambda *_a, **_k:
                        (None, {"provider_id": "99qh.inventory", "status": "no_data"}))


def observed():
    return {"data": {"linked_contract": "铜", "contract_code": "CU0", "ts_code": "CU.SHF",
        "price_trend": "区间 +8.6%", "inventory": "旧库存展示",
        "inventory_detail": {"trade_date": "2026-09-18", "ts_code": "CU", "exchange": "SHFE",
            "source_interface": "fut_inv_weekly", "provider": "tushare_proxy_futures",
            "records": [{"ts_code": "CU", "trade_date": "20260918", "exchange": "SHFE",
                "warehouse": "总计", "cur_total": 100, "cur_futures": 80, "unit": "吨"}]}},
        "field_sources": {"inventory": "tushare_proxy_futures", "price_trend": "tushare_proxy_futures"}}


def normalize(result):
    return normalize_futures_inventory_result(result, as_of_date=TARGET)


def test_subtotal_and_registered_portion_stay_distinct_and_inputs_immutable():
    result = observed(); original = deepcopy(result)
    output = normalize(result)
    assert result == original
    assert output["data"]["inventory"] == "2026-09-18 上期所仓单对应库存 80吨"
    assert output["data"]["inventory_detail"]["quantity"] == 80
    assert output["data"]["inventory_detail"]["inventory_subtotal"] == 100
    assert output["data"]["inventory_policy"]["basis"] == BASIS
    assert output["field_sources"]["inventory"]["source_fields"] == ["cur_futures", "unit", "trade_date", "warehouse"]
    assert output["field_sources"]["inventory"]["provider"] == "tushare_proxy_futures"
    assert normalize(output) is output


@pytest.mark.parametrize("fault", ["subtotal_only", "generic_stock", "wrong_contract", "conflicting_price_contract",
    "future", "stale", "wrong_unit", "part_larger_than_total", "boolean_registered", "ambiguous_total", "mixed_table", "no_original_table"])
def test_incoherent_or_unverified_inventory_never_fills_the_native_field(fault):
    result = observed(); data = result["data"]; detail = data["inventory_detail"]; row = detail["records"][0]
    if fault == "subtotal_only":
        row.pop("cur_futures")
    elif fault == "generic_stock":
        detail.update(source_interface="99qh.stockIn", stock=16620)
    elif fault == "wrong_contract":
        detail["ts_code"] = "AU"
    elif fault == "conflicting_price_contract":
        data["ts_code"] = "AU.SHF"
    elif fault in {"future", "stale"}:
        detail["trade_date"] = row["trade_date"] = "2026-09-25" if fault == "future" else "2026-07-01"
    elif fault == "wrong_unit":
        row["unit"] = "千克"
    elif fault == "part_larger_than_total":
        row["cur_futures"] = 120
    elif fault == "boolean_registered":
        row["cur_futures"] = True
    elif fault == "ambiguous_total":
        detail["records"].append({**row, "grade": "另一个总计", "cur_total": 200})
    elif fault == "mixed_table":
        detail["records"].append({**row, "warehouse": "仓库", "ts_code": "AU"})
    else:
        detail.pop("records")
    # A previously cached subtotal must not survive failed validation.
    detail["total"] = 999
    output = normalize(result)
    assert "inventory" not in output["data"]
    assert "total" not in output["data"]["inventory_detail"]
    assert output["data"]["inventory_status"]["status"] == "missing"
    assert output["data"]["inventory_rejected_observation"]["used_for_inventory"] is False
    assert "inventory" not in output["field_sources"]
    assert output["data"]["price_trend"] == "区间 +8.6%"
    assert output["data"]["linked_contract"] == "铜"


def test_actual_zero_is_valid_without_fabricating_a_warehouse_subtotal():
    result = observed(); row = result["data"]["inventory_detail"]["records"][0]
    row.update(cur_total=None, cur_futures=0)
    output = normalize(result)
    assert output["data"]["inventory_detail"]["quantity"] == 0
    assert output["data"]["inventory_detail"]["inventory_subtotal"] is None
    assert output["data"]["inventory_status"]["status"] == "observed"
    assert "其中" not in output["data"]["inventory"]


def test_equal_subtotal_and_registered_inventory_is_valid_when_original_table_proves_both():
    result = observed(); result["data"]["inventory_detail"]["records"][0]["cur_futures"] = 100
    assert normalize(result)["data"]["inventory_status"]["status"] == "observed"


def test_precious_metals_use_kilograms_instead_of_silently_changing_units():
    result = observed(); data = result["data"]; detail = data["inventory_detail"]; row = detail["records"][0]
    data.update(contract_code="AG0", ts_code="AG.SHF", linked_contract="白银")
    detail["ts_code"] = row["ts_code"] = "AG"; row["unit"] = "千克"
    assert normalize(result)["data"]["inventory_detail"]["unit"] == "千克"


@pytest.mark.parametrize("as_of_date", [None, TARGET])
def test_common_source_boundary_rejects_unverified_lower_source_inventory(monkeypatch, as_of_date):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension
    import research_system.adapters.vendors.tushare_dimension_router as router
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k:
        {"data": {"linked_contract": "铜", "contract_code": "CU0", "price_trend": "+8.6%"},
         "_pipeline": {"quality": "partial"}, "source": "tushare_proxy:futures"})
    result = run_preferred_dimension("9_futures", "002371.SZ",
        lambda: {"data": {"inventory": "16620吨"}, "source": "99qh"}, as_of_date=as_of_date)
    assert "inventory" not in result["data"]
    assert result["data"]["inventory_status"]["status"] == "missing"
    assert result["data"]["inventory_policy"]["version"] == POLICY_VERSION


def test_native_skill_without_tushare_also_uses_policy_without_promoting_metadata_to_available(monkeypatch):
    from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import FuturesSnapshotSkill
    import research_system.adapters.vendors.tushare_dimension_router as router
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    skill = FuturesSnapshotSkill()
    monkeypatch.setattr(skill, "_collect", lambda **_k:
        {"contract_code": "CU0", "linked_contract": "铜", "availability": "data_gap", "inventory": "仓单80吨"})
    result = skill._collect_with_priority(query="北方华创", symbol="002371", dependencies={}, as_of_date=TARGET)
    assert result["availability"] == "data_gap"
    assert "inventory" not in result
    assert result["inventory_status"]["status"] == "missing"
