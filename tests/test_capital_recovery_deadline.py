from datetime import date, datetime
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

from domain_packs.finance_ashare.skills.capital_flow_snapshot import skill as capital
from domain_packs.finance_ashare.tools import snapshot_collector as collector
from research_system.adapters.vendors.provider_execution import execute_provider_chain
from research_system.adapters.vendors.provider_registry import ProviderSpec, VendorProviderRegistry
from research_system.adapters.vendors.tushare_margin import SHANGHAI
from research_system.adapters.vendors.tushare_signal_adapter import TuShareCapitalFlowAdapter
from research_system.adapters.vendors.uzi_request_timeout import uzi_request_timeout_scope
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.runtime.platform.settings import Settings


def provider(name):
    return ProviderSpec(provider_id=name+"_capital_flow", source_id=name, vendor_name=name,
                        markets=("cn_equity",), dims=("capital_flow",), access="sdk")


def test_slow_lower_source_does_not_discard_preferred_observation():
    release = Event()
    def slow():
        release.wait(3)
        return {"margin_recent": [{"rzye": 999}]}
    start = monotonic()
    try:
        with uzi_request_timeout_scope(total_timeout_seconds=0.4):
            result = execute_provider_chain(providers=[provider("tushare_proxy"), provider("tushare")],
                loaders={"tushare_proxy_capital_flow": lambda: {"margin_recent": [{"rzye": 123}]},
                         "tushare_capital_flow": slow}, merge_preferred=True, bounded_loaders=True)
        assert monotonic()-start < 1.2
        assert result.facts["margin_recent"] == [{"rzye": 123}]
        assert result.trace[-1]["error_type"] == "TimeoutError"
        assert result.availability == "available"
    finally:
        release.set()


def test_first_source_is_bounded_too():
    release = Event()
    try:
        with uzi_request_timeout_scope(total_timeout_seconds=0.4):
            result = execute_provider_chain(providers=[provider("tushare_proxy")],
                loaders={"tushare_proxy_capital_flow": lambda: release.wait(3)},
                merge_preferred=True, bounded_loaders=True)
        assert result.availability == "provider_unavailable"
        assert result.trace[0]["error_type"] == "TimeoutError"
    finally:
        release.set()


def test_skill_forwards_exact_cutoff_to_tushare_and_retains_source_priority(tmp_path):
    settings = Settings.from_env(tmp_path).model_copy(update={"tushare_proxy_token": "test", "tushare_token": "test2",
        "tushare_proxy_url": "https://proxy.example.test"})
    skill = capital.CapitalFlowSnapshotSkill(VendorProviderRegistry(settings))
    skill.adapters = {"tushare_proxy_capital_flow": TuShareCapitalFlowAdapter("test")}
    cutoff = datetime(2026, 9, 24, 9, tzinfo=SHANGHAI)
    with patch.object(TuShareCapitalFlowAdapter, "get_capital_flow_snapshot", return_value={"margin_recent": [{"rzye": 1}]}) as get:
        result = skill.run(query="资金流", symbol="002371.SZ", as_of_date=date(2026, 9, 24), cutoff_at=cutoff)
    assert get.call_args.kwargs["cutoff_at"] == cutoff
    assert result["source_trace"][0]["provider_id"] == "tushare_proxy_capital_flow"


def test_scoped_recovery_persists_all_declared_fields_and_derived_provenance(tmp_path):
    fields = {"margin_recent": [{"ts_code": "002371.SZ", "trade_date": "20261022", "rzye": 123}],
        "margin_trend": "融资余额上升10%", "margin_trend_details": {"change_pct": 10},
        "margin_coverage": {"status": "available", "policy": "capital-margin-disclosure-v3"},
        "holder_count_history": [{"holder_num": 100}],
        "institutional_history": {"fund": [1], "quarters": ["26Q2"]},
        "main_fund_flow_20d": [{"date": "20261022", "main_net_inflow": 1}]}
    recovery = {"facts": {"availability": "available", **fields},
        "source": {"provider_id": "tushare_proxy_capital_flow", "source_id": "tushare_proxy"},
        "field_sources": {"margin_recent": {"provider": "tushare_proxy_capital_flow", "origin": "direct"},
                          "margin_trend": {"provider": "tushare_proxy_capital_flow", "origin": "derived"}},
        "source_trace": [{"provider_id": "tushare_proxy_capital_flow", "status": "available"}]}
    registry = VendorProviderRegistry(Settings.from_env(tmp_path))
    with patch.object(capital.CapitalFlowSnapshotSkill, "run", return_value=recovery):
        result = collector._scoped_capital_flow_recovery_snapshot(query="资金流", symbol="002371.SZ", provider_registry=registry)
    raw = UziSnapshotAdapter._raw_data(result["facts"])
    for key, value in fields.items():
        assert raw[key] == value
    assert result["quality_status"] == "degraded"  # northbound is still absent.
    assert result["missing_fields"] == ["northbound"]
    assert "error" not in result["facts"]["_uzi_raw_result"]
    assert result["facts"]["_uzi_recovery_original_result"]["error"]
    assert result["field_sources"]["margin_trend"]["origin"] == "derived"
