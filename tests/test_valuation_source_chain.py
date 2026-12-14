from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.akshare_pit_context_adapter import AkSharePitContextAdapter
from research_system.adapters.vendors.uzi_valuation_sources import POLICY, complete
from research_system.runtime.platform.settings import Settings
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority

TARGET = date(2026, 9, 24)


class Frame:
    def __init__(self, rows):
        self.rows = rows
        self.empty = not rows
    def to_dict(self, *_args):
        return self.rows


class Client:
    def __init__(self, *, industry_pe=105.6, pe=83.37, code="850818.SI", history_error=False):
        self.industry_pe, self.pe, self.code = industry_pe, pe, code
        self.history_error = history_error
        self.calls = []

    def query(self, api, **params):
        self.calls.append((api, params))
        if api == "daily_basic":
            if self.history_error:
                raise PermissionError("do-not-leak-private-token")
            return Frame([{"trade_date": day, "pe_ttm": pe, "pb": 10, "close": 600,
                           "total_share": 70000} for day, pe in [("20260923", 80), ("20260924", self.pe)]])
        if api == "index_member_all":
            return Frame([{"ts_code": "002371.SZ", "l3_code": self.code, "l3_name": "半导体设备",
                           "in_date": "20210101", "out_date": None}])
        if api == "sw_daily":
            return Frame([{"ts_code": self.code, "trade_date": "20260924", "name": "半导体设备",
                           "pe": self.industry_pe, "pb": 12.93}])
        if api == "income":
            return Frame([{"end_date": "20251231", "ann_date": "20260418", "f_ann_date": "20260418",
                           "report_type": "1", "n_income_attr_p": 5e9}])
        return Frame([])


def cninfo_result(day="20260924", pe=44.64, symbol="002371"):
    return {"metrics": {"industry_name_match": "专用设备制造业", "industry_pe_weighted": pe,
                        "data_date": day},
            "field_source": {"symbol": symbol, "classification_code": "C35",
                             "classification_standard": "证监会行业分类标准（2012）"},
            "source_trace": []}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    settings = Settings.from_env(tmp_path).model_copy(update={
        "tushare_proxy_token": "proxy-private", "tushare_token": "official-private",
        "tushare_proxy_url": "https://example.invalid", "tushare_request_timeout_seconds": 1})
    class Clock:
        @staticmethod
        def now(_tz): return datetime(2026, 9, 24)
    monkeypatch.setattr(router, "datetime", Clock)
    cninfo = Mock(return_value=cninfo_result())
    monkeypatch.setattr(AkSharePitContextAdapter, "get_company_cninfo_metrics", cninfo)
    return settings, cninfo


def route(setup, monkeypatch, clients, *, historical=True):
    factory = Mock(side_effect=clients)
    monkeypatch.setattr(router, "create_tushare_client", factory)
    result = router.collect_preferred_dimension("10_valuation", "002371.SZ", settings=setup[0],
                                               as_of_date=TARGET if historical else None)
    return result, factory


@pytest.mark.parametrize("historical", [False, True])
def test_complete_proxy_stops_without_lower_sources(setup, monkeypatch, historical):
    result, factory = route(setup, monkeypatch, [Client()], historical=historical)
    assert factory.call_count == 1
    setup[1].assert_not_called()
    assert complete(result["data"])
    assert result["_pipeline"]["quality"] == "complete"
    assert result["_valuation_source_policy"] == POLICY
    assert result["data"]["industry_valuation_basis"]["classification_system"] == "SW2021"
    assert result["data"]["query_window"]["end"] == "2026-09-24"


@pytest.mark.parametrize("historical", [False, True])
def test_official_fills_missing_pe_and_atomically_supplies_its_basis(setup, monkeypatch, historical):
    result, factory = route(setup, monkeypatch, [Client(industry_pe=None, code="FIRST.SI"),
                                               Client(industry_pe=106, pe=90, code="SECOND.SI")], historical=historical)
    assert [call.kwargs["source_id"] for call in factory.call_args_list] == ["tushare_proxy", "tushare"]
    data = result["data"]
    assert data["pe"] == 83.37 and data["industry_pe"] == 106
    assert data["industry_valuation_basis"]["industry_code"] == "SECOND.SI"
    assert result["field_sources"]["industry_pe"]["provider"] == "tushare_valuation"
    setup[1].assert_not_called()


@pytest.mark.parametrize("historical", [False, True])
def test_two_missing_sw_observations_fall_back_to_dated_company_csrc(setup, monkeypatch, historical):
    result, _ = route(setup, monkeypatch, [Client(industry_pe=None), Client(industry_pe=None)], historical=historical)
    setup[1].assert_called_once_with(symbol="002371.SZ", as_of_date=TARGET)
    assert result["data"]["industry_pe"] == 44.64
    basis = result["data"]["industry_valuation_basis"]
    assert basis["classification_system"] == "CSRC"
    assert basis["statistic"] == "static_weighted_average"
    assert basis["industry_name"] == "专用设备制造业"
    assert result["field_sources"]["industry_pe"]["provider"] == "akshare_cninfo_valuation"
    assert "industry_pb" not in result["data"]  # Never retain SW PB under a CSRC basis.
    assert complete(result["data"])


def test_history_permission_failure_does_not_skip_proxy_industry_pe(setup, monkeypatch):
    result, _ = route(setup, monkeypatch, [Client(history_error=True), Client(industry_pe=999)])
    assert result["data"]["industry_pe"] == 105.6
    assert result["field_sources"]["industry_pe"]["provider"] == "tushare_proxy_valuation"
    assert result["field_sources"]["pe"] == "tushare_valuation"
    assert complete(result["data"])
    assert "do-not-leak" not in repr(result)


@pytest.mark.parametrize("historical", [False, True])
def test_cninfo_survives_both_endpoint_failures_and_historical_projection(setup, monkeypatch, historical):
    result, _ = route(setup, monkeypatch, [PermissionError("secret"), TimeoutError("secret")], historical=historical)
    assert result["_source"]["source_id"] == "akshare_cninfo"
    assert result["data"]["industry_pe"] == 44.64
    from domain_packs.finance_ashare.tools.snapshot_collector import _point_in_time_uzi_projection
    assert _point_in_time_uzi_projection("valuation", {"_uzi_raw_result": result})["industry_pe"] == 44.64
    assert "secret" not in repr(result)


@pytest.mark.parametrize("bad", [cninfo_result(day="20260925"), cninfo_result(pe=0),
                                 cninfo_result(pe=float("nan")), cninfo_result(symbol="000001")])
def test_invalid_cninfo_cannot_fill_the_gap_or_accept_legacy_market_mean(setup, monkeypatch, bad):
    setup[1].return_value = bad
    result, _ = route(setup, monkeypatch, [Client(industry_pe=None), Client(industry_pe=None)])
    assert result["data"].get("industry_pe") is None
    enriched = source_priority._merge_native_missing(result, {"source": "old_native",
        "data": {"industry_pe": 25, "industry_valuation_basis": {"scope": "market"}, "extra": "retained"}})
    assert enriched["data"].get("industry_pe") is None
    assert "industry_valuation_basis" not in enriched["data"]
    assert enriched["data"]["extra"] == "retained"


def test_lower_native_cannot_change_selected_classification_or_date(setup, monkeypatch):
    result, _ = route(setup, monkeypatch, [Client()])
    enriched = source_priority._merge_native_missing(result, {"source": "old_native", "data": {
        "industry_pe": 44, "industry_pe_fallback_reason": "market mean",
        "industry_valuation_basis": {"classification_system": "CSRC", "new_metadata": "wrong"}}})
    assert enriched["data"]["industry_valuation_basis"] == result["data"]["industry_valuation_basis"]
    assert "industry_pe_fallback_reason" not in enriched["data"]


@pytest.mark.parametrize("historical", [False, True])
def test_shared_pack_boundary_preserves_cninfo_primary_without_legacy_mean(setup, monkeypatch, historical):
    from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import UziSourceSnapshotSkill
    class Valuation(UziSourceSnapshotSkill):
        snapshot_type = "valuation"
    factory = Mock(side_effect=[PermissionError("secret"), PermissionError("secret")])
    monkeypatch.setattr(router, "create_tushare_client", factory)
    skill = Valuation(SimpleNamespace(settings=setup[0]))
    monkeypatch.setattr(skill, "_collect", lambda **_kwargs: {
        "valuation": {"pe": 20, "pb": 3, "industry_pe": 999}, "availability": "available",
        "_source": {"provider_id": "legacy", "source_id": "legacy", "vendor": "legacy"}})
    facts = skill._collect_with_priority(query="test", symbol="002371.SZ", dependencies={},
                                         as_of_date=TARGET if historical else None)
    assert facts["industry_pe"] == 44.64
    assert facts["pe"] == 20
    assert facts["_uzi_raw_result"]["_valuation_source_policy"] == POLICY
    assert "valuation" not in facts


def test_complete_valuation_skips_native_in_shared_runtime_boundary(setup, monkeypatch):
    monkeypatch.setattr(router, "create_tushare_client", Mock(side_effect=[Client()]))
    fallback = Mock(side_effect=AssertionError("complete result must not refetch"))
    result = source_priority.run_preferred_dimension("10_valuation", "002371.SZ", fallback,
                                                     settings=setup[0], as_of_date=TARGET)
    assert complete(result["data"])
    fallback.assert_not_called()
