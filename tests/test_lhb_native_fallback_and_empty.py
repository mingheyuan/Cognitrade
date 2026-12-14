"""Native LHB fallback and evidence-backed empty-state regressions."""
import ast
from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pandas as pd
import pytest

from domain_packs.finance_ashare.skills.lhb_snapshot.skill import LHBSnapshotSkill
from research_system.adapters.vendors import akshare_lhb_adapter as vendor
from research_system.market_data.native_field_contracts import native_field_quality
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.market_data import ingestion
from research_system.runtime import event_store as otel

DAY = date(2026, 9, 24)
CODE = "002371.SZ"


@pytest.fixture
def sdk(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Offline LHB regressions must not contact a source")
    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr(vendor, "call_with_retry", lambda loader, **kwargs: loader())
    dates = Mock(return_value=pd.DataFrame({"交易日": ["20260924", "20260901"]}))
    details = Mock()
    monkeypatch.setattr(vendor.ak, "stock_lhb_stock_detail_date_em", dates)
    monkeypatch.setattr(vendor.ak, "stock_lhb_stock_detail_em", details)
    return SimpleNamespace(dates=dates, details=details)


def native_split(rows):
    """Execute the unchanged pinned split as an independent oracle."""
    path = Path(__file__).resolve().parents[1] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_lhb.py"
    nodes = [node for node in ast.parse(path.read_text()).body
             if isinstance(node, ast.FunctionDef) and node.name in {"_is_institutional", "split_inst_vs_youzi"}]
    scope = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return scope["split_inst_vs_youzi"](rows)


def test_all_listing_dates_and_all_seats_feed_native_count_and_split_before_truncation(sdk):
    def detail(**kwargs):
        return pd.DataFrame([
            {"交易营业部名称": "机构专用" if i % 2 else "普通证券营业部",
             "买入金额": i * 10, "卖出金额": i, "序号": i}
            for i in range(31)
        ])
    sdk.details.side_effect = detail
    data = vendor.AkShareLHBAdapter().get_lhb_snapshot(symbol=CODE, as_of_date=DAY)
    assert sdk.details.call_args_list == [
        call(symbol="002371", date="20260924", flag="买入"), call(symbol="002371", date="20260924", flag="卖出"),
        call(symbol="002371", date="20260901", flag="买入"), call(symbol="002371", date="20260901", flag="卖出")]
    assert data["lhb_count_30d"] == 2
    assert len(data["buy_detail"]) == len(data["sell_detail"]) == 62
    assert data["lhb_listing_days_30d"] == 2
    assert len(data["lhb_records"]) == 124
    assert {row["上榜日"] for row in data["buy_detail"]} == {"20260924", "20260901"}
    assert data["inst_vs_youzi"]["youzi_buy"] == 0
    assert data["inst_vs_youzi"]["unclassified_buy"] > 0
    assert data["lhb_query_coverage"]["seat_queries_complete"] is True


def test_partial_day_failure_keeps_observed_seats_but_never_claims_complete_count_or_zero(sdk):
    def detail(**kwargs):
        if kwargs["date"] == "20260924":
            raise TimeoutError("source timeout")
        return pd.DataFrame([{"交易营业部": "机构专用", "买入金额": 10, "卖出金额": 2}])
    sdk.details.side_effect = detail
    data = vendor.AkShareLHBAdapter().get_lhb_snapshot(symbol=CODE, as_of_date=DAY)
    assert data["observation_status"] == "partial_non_empty"
    assert data["lhb_records"][0]["上榜日"] == "20260901"
    assert data["lhb_count_30d"] == 2 and "inst_vs_youzi" not in data
    assert data["lhb_query_coverage"]["failed_listing_dates"] == [{"date": "20260924", "side": side, "error_type": "TimeoutError"} for side in ("0", "1")]


def test_partial_preferred_observation_falls_back_as_a_whole_without_mixing_seats(sdk):
    from research_system.adapters.vendors.provider_registry import ProviderSpec
    sdk.details.return_value = pd.DataFrame([{"营业部名称": "机构专用", "买入金额": 10, "卖出金额": 20}])
    providers = [ProviderSpec(provider_id=key, source_id=source, vendor_name=source,
                             markets=("cn_equity",), dims=("lhb",), access="sdk")
                 for key, source in (("tushare_proxy_lhb", "tushare_proxy"), ("akshare_lhb", "akshare_lhb"))]
    skill = LHBSnapshotSkill()
    skill.provider_registry = SimpleNamespace(get_provider_chain=lambda *args: providers,
                                             source_confidence=lambda provider: "medium")
    skill.adapters["tushare_proxy_lhb"] = SimpleNamespace(get_lhb_snapshot=lambda **kwargs: {
        "observation_status": "partial_non_empty", "lhb_records": [{"营业部名称": "异口径席位"}],
        "lhb_count_30d": 9, "inst_vs_youzi": {"institutional_buy": 999},
        "lhb_query_coverage": {"listing_queries_complete": False, "seat_queries_complete": True}})
    result = skill.run(query="龙虎榜", symbol=CODE, as_of_date=DAY)
    facts = result["facts"]
    assert result["source"]["provider_id"] == "akshare_lhb"
    assert facts["lhb_count_30d"] == 2
    assert len(facts["lhb_records"]) == 4
    assert facts["inst_vs_youzi"]["institutional_net"] == -20
    assert facts["inst_vs_youzi"]["youzi_net"] == 0
    assert facts["lhb_query_coverage"]["result_count"] == 4
    assert result["source_trace"][0]["status"] == "provider_unavailable"


def test_complete_preferred_observation_keeps_priority_and_does_not_query_lower_sources(sdk):
    from research_system.adapters.vendors.provider_registry import ProviderSpec
    providers = [ProviderSpec(provider_id=key, source_id=source, vendor_name=source,
                             markets=("cn_equity",), dims=("lhb",), access="sdk")
                 for key, source in (("tushare_proxy_lhb", "tushare_proxy"), ("akshare_lhb", "akshare_lhb"))]
    skill = LHBSnapshotSkill()
    complete = empty_facts(sdk)
    sdk.dates.reset_mock()
    skill.provider_registry = SimpleNamespace(get_provider_chain=lambda *args: providers,
                                             source_confidence=lambda provider: "medium")
    skill.adapters["tushare_proxy_lhb"] = SimpleNamespace(get_lhb_snapshot=lambda **kwargs: deepcopy(complete))
    result = skill.run(query="龙虎榜", symbol=CODE, as_of_date=DAY)
    assert result["source"]["provider_id"] == "tushare_proxy_lhb"
    assert result["facts"]["lhb_count_30d"] == 0
    assert result["facts"]["matched_youzi"] == []
    assert len(result["source_trace"]) == 1
    sdk.dates.assert_not_called()


@pytest.mark.parametrize("response", [None, pd.DataFrame()])
def test_known_listing_but_no_seat_response_is_missing_not_no_listing(sdk, response):
    sdk.details.return_value = response
    with pytest.raises(ValueError, match="no seat records"):
        vendor.AkShareLHBAdapter().get_lhb_snapshot(symbol=CODE, as_of_date=DAY)


@pytest.mark.parametrize("frame", [pd.DataFrame({"其他列": ["20260702"]}), pd.DataFrame({"交易日": ["invalid"]})])
def test_invalid_listing_schema_cannot_prove_a_zero_window(sdk, frame):
    sdk.dates.return_value = frame
    with pytest.raises(ValueError):
        vendor.AkShareLHBAdapter().get_lhb_snapshot(symbol=CODE, as_of_date=DAY)


def empty_facts(sdk):
    sdk.dates.return_value = pd.DataFrame({"交易日": ["20260702"]})
    return LHBSnapshotSkill().run(query="龙虎榜", symbol=CODE, as_of_date=DAY)["facts"]


def test_exact_thirty_calendar_dates_include_asof_and_exclude_day_minus_thirty(sdk):
    sdk.dates.return_value = pd.DataFrame({"交易日": ["20260825", "20260826", "20260924", "20260925"]})
    sdk.details.return_value = pd.DataFrame([{"营业部名称": "机构专用", "买入金额": 10, "卖出金额": 2}])
    data = vendor.AkShareLHBAdapter().get_lhb_snapshot(symbol=CODE, as_of_date=DAY)
    assert data["lhb_count_30d"] == 2
    assert {call.kwargs["date"] for call in sdk.details.call_args_list} == {"20260826", "20260924"}
    assert data["lhb_query_coverage"]["start"] == "2026-08-26"


def test_no_listing_preserves_native_four_fields_and_waives_only_proved_empty_lists(sdk):
    facts = empty_facts(sdk)
    assert facts["lhb_count_30d"] == 0
    assert facts["lhb_records"] == facts["matched_youzi"] == []
    assert all(value == 0 for value in facts["inst_vs_youzi"].values())
    quality = native_field_quality("16_lhb", {"raw": facts})
    assert quality["quality"] == "full"
    assert quality["data_gaps"] == []
    assert quality["allowed_empty_fields"] == {
        "lhb_records": "lhb_verified_no_listing_in_window",
        "matched_youzi": "lhb_verified_no_listing_in_window",
    }
    sdk.details.assert_not_called()


def test_known_youzi_in_older_rows_is_matched_before_public_thirty_row_truncation(sdk):
    def detail(**kwargs):
        name = "普通营业部" if kwargs["date"] == "20260924" else "国泰君安证券股份有限公司上海江苏路证券营业部"
        return pd.DataFrame([{"营业部名称": name, "买入金额": 10, "卖出金额": 2, "序号": i}
                             for i in range(31)])
    sdk.details.side_effect = detail
    facts = LHBSnapshotSkill().run(query="龙虎榜", symbol=CODE, as_of_date=DAY)["facts"]
    assert facts["matched_youzi"]
    assert facts["matched_youzi_query_status"]["seat_record_count"] == 124
    assert facts["lhb_count_30d"] == 2
    assert all(row["上榜日"] == "20260901" for rows in facts["matched_youzi_detail"].values() for row in rows)


def test_unmatched_disclosed_seats_are_valid_no_known_youzi_not_missing(sdk):
    sdk.details.return_value = pd.DataFrame([{"营业部名称": "普通营业部", "买入金额": 10, "卖出金额": 2}])
    facts = LHBSnapshotSkill().run(query="龙虎榜", symbol=CODE, as_of_date=DAY)["facts"]
    quality = native_field_quality("16_lhb", {"raw": facts})
    assert facts["matched_youzi"] == []
    assert quality["quality"] == "full" and quality["data_gaps"] == []
    assert quality["allowed_empty_fields"]["matched_youzi"] == "lhb_verified_no_known_youzi_match"


@pytest.mark.parametrize("bad_proof", ["missing", "incomplete", "short_window", "null", "absent"])
def test_label_alone_failure_and_absent_or_null_are_never_waived(sdk, bad_proof):
    facts = empty_facts(sdk)
    if bad_proof == "missing":
        del facts["lhb_query_coverage"]
    elif bad_proof == "incomplete":
        facts["lhb_query_coverage"]["seat_queries_complete"] = False
    elif bad_proof == "short_window":
        facts["lhb_query_coverage"]["start"] = DAY.isoformat()
    elif bad_proof == "null":
        facts["lhb_records"] = None
    else:
        del facts["lhb_records"]
    assert "lhb_records" in native_field_quality("16_lhb", {"raw": facts})["data_gaps"]


def test_telemetry_labels_proved_no_listing_as_allowed_empty_without_gap_counts_or_mutation(sdk, monkeypatch):
    facts = empty_facts(sdk)
    payload = {"raw": facts}
    before = deepcopy(payload)
    events = []
    monkeypatch.setattr(otel, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(otel, "telemetry_event", lambda name, **kwargs: events.append((name, kwargs)))
    otel.observe_data_fields(payload=payload, field_sources={"$": "akshare_lhb"},
                             attributes={"dimension": "16_lhb", "availability": "verified_empty"})
    rows = {row["attributes"]["field_path"]: row["attributes"] for name, row in events if name == "data.field"}
    for key in ("lhb_records", "matched_youzi"):
        row = rows[f"raw.{key}"]
        assert row["field_status"] == "allowed_empty" and row["field_state"] == "empty"
        assert row["allowed_empty_count"] == 1
        assert row["native_gap_count"] == row["optional_missing_count"] == row["missing_count"] == 0
        assert row["empty_reason"] == "lhb_verified_no_listing_in_window"
    assert payload == before


def test_failed_preferred_source_then_proved_fallback_zero_persists_and_observes_as_no_gap(sdk, monkeypatch):
    facts = empty_facts(sdk)
    snapshot = {
        "snapshot_type": "lhb", "facts": facts, "quality_status": "available",
        "source": {"provider_id": "akshare_lhb"},
        "source_trace": [
            {"provider_id": "tushare_proxy_lhb", "status": "timeout"},
            {"provider_id": "tushare_lhb", "status": "provider_unavailable"},
            {"provider_id": "akshare_lhb", "status": "available"},
        ],
        "historical_reconstruction": {
            "safe": True, "strategy": "dated_series", "requested_as_of_date": DAY.isoformat(),
            "window_start": facts["lhb_query_coverage"]["start"], "window_end": DAY.isoformat(),
        },
    }
    ingest = UziSnapshotAdapter().adapt(snapshot, symbol=CODE, market="cn_equity",
                                       exchange_timezone="Asia/Shanghai", as_of_date=DAY)
    assert ingest.status.value == "verified_empty"
    assert ingest.payload == {}  # Actual native empties are retained in a hash-bound marker.
    assert ingest.query_manifest["native_field_contract"]["data_gaps"] == []
    assert ingest.query_manifest["required_sources"] == ["akshare_lhb"]
    assert len(ingest.query_manifest["source_trace"]) == 3
    assert ingest.validation["audit_passed"] is True

    stored = SimpleNamespace(id="test-snapshot", content_hash="stored-hash", symbol=CODE, dimension="16_lhb",
                             as_of_date=DAY, status=ingest.status.value, origin="provider", collection_task_id="test-task",
                             source_version=ingest.source_version, contract_version=ingest.contract_version,
                             payload_json=ingest.payload, query_manifest_json=ingest.query_manifest,
                             validation_json=ingest.validation, field_sources_json=ingest.field_sources)
    events = []
    monkeypatch.setattr(ingestion, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(otel, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(otel, "telemetry_event", lambda name, **kwargs: events.append((name, kwargs)))
    ingestion.observe_snapshot(stored)
    summary = next(row["attributes"] for name, row in events if name == "data.snapshot")
    assert summary["native_gap_field_count"] == summary["optional_missing_field_count"] == 0
    assert summary["allowed_empty_field_count"] >= 2
