"""Industry identity and valuation must refer to the requested date and group."""
from datetime import date

from research_system.adapters.vendors.tushare_dimension_router import (
    DimensionQueries,
    collect_industry,
)
from tests.test_tushare_dimension_router import DimensionClientStub


def test_historical_industry_recovers_former_member_and_keeps_valuation_basis():
    client = DimensionClientStub({
        "index_member_all": lambda p: [
            {"ts_code": "002371.SZ", "l3_code": "OLD.SI", "l3_name": "半导体设备",
             "in_date": "20200101", "out_date": "20261001", "is_new": "N"}
        ] if p["is_new"] == "N" else [
            {"ts_code": "002371.SZ", "l3_code": "FUTURE.SI", "l3_name": "未来行业",
             "in_date": "20261001", "out_date": None, "is_new": "Y"}
        ],
        "sw_daily": [
            {"ts_code": "OTHER.SI", "trade_date": "20260924", "pe": 999, "pb": 999},
            {"ts_code": "OLD.SI", "trade_date": "20260925", "pe": 999, "pb": 999},
            {"ts_code": "OLD.SI", "trade_date": "20260901", "pe": 999, "pb": 999},
            {"ts_code": "OLD.SI", "name": "半导体设备", "trade_date": "20260924", "pe": 105.6, "pb": 12.93},
        ],
    })
    data = collect_industry(DimensionQueries(client, date(2026, 9, 24)), "002371.SZ")
    assert [p["is_new"] for api, p in client.calls if api == "index_member_all"] == ["Y", "N"]
    assert data["industry"] == "半导体设备"
    assert data["industry_pe"] == 105.6 and data["industry_pb"] == 12.93
    assert data["industry_valuation_basis"]["industry_code"] == "OLD.SI"
    assert data["industry_valuation_basis"]["classification_system"] == "SW2021"
    assert data["_field_provenance"]["industry_pe"]["source_fields"] == ["pe"]
    assert "cninfo_metrics" not in data


def test_membership_expiring_on_target_date_cannot_supply_current_valuation():
    client = DimensionClientStub({"index_member_all": [
        {"ts_code": "002371.SZ", "l3_code": "OLD.SI", "l3_name": "旧行业",
         "in_date": "20200101", "out_date": "20260924"}
    ]})
    assert collect_industry(DimensionQueries(client, date(2026, 9, 24)), "002371.SZ") == {}
    assert not any(api == "sw_daily" for api, _ in client.calls)
