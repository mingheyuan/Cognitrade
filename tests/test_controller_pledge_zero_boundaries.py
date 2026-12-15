"""Evidence-backed no-outstanding states survive every production boundary."""
from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.controller_pledge import (
    apply_pledge_status,
    derive_controller_pledge,
)
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.runtime import event_store as otel


TICKER = "002371.SZ"


def no_outstanding_data(cutoff=date(2026, 9, 24), *, query_status="success"):
    data = derive_controller_pledge(
        [{"ts_code": TICKER, "act_name": "北京电子控股有限责任公司"}], [],
        ticker=TICKER, cutoff=cutoff,
    )
    stat_date = "20260924" if cutoff.month == 9 else "20261016"
    return apply_pledge_status(
        data, ticker=TICKER, cutoff=cutoff, detail_query_status=query_status,
        stat_history=[{"ts_code": TICKER, "end_date": "20260605", "pledge_count": 0,
                       "unrest_pledge": 0, "rest_pledge": 0, "pledge_ratio": 0}],
        stat_query_status=query_status,
        market_rows=[{"ts_code": "600519.SH", "end_date": stat_date,
                      "pledge_count": 10, "unrest_pledge": 75.67, "rest_pledge": 0}],
        market_date=stat_date, market_query_status=query_status,
        market_evidence={"complete": True, "scope": "all_market",
                         "source_provider": "tushare_proxy", "source_endpoint": "tushare_proxy"},
    )


def snapshot(data, cutoff):
    result = {
        "snapshot_type": "governance", "symbol": TICKER,
        "retrieved_at": "2026-10-23T10:00:00+08:00", "quality_status": "partial",
        "facts": {"_uzi_raw_result": {"data": data, "source": "tushare_proxy"}},
        "source": {"provider_id": "tushare_proxy_governance"},
        "historical_reconstruction": {
            "safe": True, "requested_as_of_date": cutoff.isoformat(), "strategy": "published_archive",
        },
    }
    if cutoff == date(2026, 10, 23):
        result.pop("historical_reconstruction")
    return result


@pytest.mark.parametrize("cutoff", [date(2026, 9, 24), date(2026, 10, 23)])
def test_normal_and_backfill_adapters_preserve_zero_status_dates_and_basis(cutoff, monkeypatch):
    from research_system.market_data import uzi_adapter

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 24, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(uzi_adapter, "datetime", TestClock)
    data = no_outstanding_data(cutoff)
    original = snapshot(data, cutoff)
    result = UziSnapshotAdapter().adapt(
        original, symbol=TICKER, market="cn_equity", exchange_timezone="Asia/Shanghai", as_of_date=cutoff,
    )
    row = result.payload["pledges"][0]
    assert row == data["pledge"][0]
    assert row["status"] == "no_outstanding_records"
    assert row["pledge_ratio"] == row["质押比例"] == 0
    assert row["inference"] is True
    assert row["last_explicit_zero_date"] == "2026-06-05"
    assert row["statistics_date"] == ("2026-09-24" if cutoff.month == 9 else "2026-10-16")
    assert row["target_cutoff"] == cutoff.isoformat()
    assert row["evidence"]
    assert "holding_amount" not in row
    assert "pledge" not in result.query_manifest["native_field_contract"]["data_gaps"]
    assert result.payload["_uzi_raw_result"] == original["facts"]["_uzi_raw_result"]


def test_lower_native_company_total_cannot_override_or_mix_zero_status_evidence():
    preferred = {"data": no_outstanding_data(), "source": "tushare_proxy",
                 "_pipeline": {"quality": "partial"}}
    original = deepcopy(preferred)
    native = {"data": {"pledge": [{"质押比例": 99, "质押笔数": 10}],
                       "actual_controller": "错误的其他公司", "insider_trades_1y": [{"name": "张三"}]}}
    settings = SimpleNamespace(tushare_proxy_token="test", tushare_token="test",
        tushare_proxy_url="https://proxy.example.test", tushare_request_timeout_seconds=2)
    with patch.object(router, "collect_preferred_dimension", return_value=preferred):
        result = source_priority.run_preferred_dimension(
            "11_governance", TICKER, lambda: native, settings=settings, as_of_date=date(2026, 9, 24),
        )
    for key in ("pledge", "controller", "actual_controller", "controller_pledge_coverage"):
        assert result["data"][key] == original["data"][key]
    assert result["data"]["company_pledge_statistics"] == native["data"]["pledge"]


def test_final_collection_quality_keeps_no_outstanding_as_present():
    from domain_packs.finance_ashare.tools.snapshots.quality import (
        apply_dimension_quality_contract,
    )

    data = no_outstanding_data()
    result = apply_dimension_quality_contract(snapshot(data, date(2026, 9, 24)))
    assert "pledge" not in result["missing_fields"]
    assert result["facts"]["_uzi_raw_result"]["data"]["pledge"] == data["pledge"]


@pytest.mark.parametrize("query_status,expected_status,expected_gap", [
    ("success", "present", 0), ("failed", "optional_gap", 1),
])
def test_field_monitoring_separates_successful_zero_from_failed_queries(monkeypatch, query_status,
                                                                     expected_status, expected_gap):
    events = []
    monkeypatch.setattr(otel, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(otel, "telemetry_event", lambda name, *, attributes=None, body=None:
                        events.append((name, dict(attributes or {}))))
    data = no_outstanding_data(query_status=query_status)
    otel.observe_data_fields(
        payload={"raw": data}, field_sources={"raw.pledge": {"provider": "tushare_proxy_governance", "origin": "derived"}},
        attributes={"dimension": "11_governance", "availability": "available"},
    )
    rows = {attrs["field_path"]: attrs for name, attrs in events if name == "data.field"}
    assert rows["raw.pledge"]["field_status"] == expected_status
    assert rows["raw.pledge"]["native_gap_count"] == expected_gap
    assert rows["raw.pledge"]["optional_missing_count"] == expected_gap
    if query_status == "success":
        assert rows["raw.pledge.*.pledge_ratio"]["field_state"] == "present"
        assert rows["raw.pledge.*.statistics_date"]["field_status"] == "present"
        assert rows["raw.pledge.*.last_explicit_zero_date"]["field_status"] == "present"
    else:
        assert "pledge" not in data
        assert data["controller_pledge_coverage"]["status"] == "missing"

