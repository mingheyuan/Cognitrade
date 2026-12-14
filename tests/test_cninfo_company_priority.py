"""Use company CSRC membership first; retain the native name mapper as fallback."""
from concurrent.futures import ThreadPoolExecutor
import importlib
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from research_system.adapters.vendors.akshare_pit_context_adapter import AkSharePitContextAdapter
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import Uzi392FetcherRuntime
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority

TARGET = date(2026, 9, 24)


def membership(code="002371", name="专用设备制造业", *, standard="证监会行业分类标准（2012）", day="2020-01-01"):
    return {"证券代码": code, "分类标准": standard, "行业编码": "C35", "行业大类": name,
            "变更日期": day}


def aggregate(name="专用设备制造业", day="2026-09-24"):
    return pd.DataFrame([{"行业名称": name, "变动日期": day, "公司数量": 405,
        "总市值-静态": 54141.5709, "净利润-静态": 0,
        "静态市盈率-加权平均": 44.64, "静态市盈率-中位数": 49.58}])


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from research_system.adapters.vendors import tushare_dimension_router as router
    from research_system.adapters.vendors import uzi_industry_evidence as evidence
    class FixedDatetime:
        @staticmethod
        def now(_tz): return datetime(2026, 9, 24)
    monkeypatch.setattr(source_priority, "datetime", FixedDatetime)
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: {
        "data": {"industry": "半导体设备", "industry_pe": 105.6, "industry_pb": 12.93},
        "source": "tushare_proxy", "_source": {"provider_id": "tushare_proxy_industry"},
        "_pipeline": {"quality": "partial"}})
    monkeypatch.setattr(evidence, "collect_materials", lambda *_a, **_k: ({}, [], []))
    return Uzi392FetcherRuntime(workspace_root=tmp_path)


def test_company_membership_selects_issuer_and_cutoff_then_exact_csrc_row(monkeypatch):
    queries=[]
    rows=[membership(), membership(name="未来行业",day="2026-09-25"),
          membership("000001",name="错误公司的行业"),
          membership(name="半导体设备",standard="申银万国行业分类标准")]
    def classification(**kwargs):
        queries.append(kwargs)
        return pd.DataFrame(rows)
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo", classification)
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
                        lambda **_k: aggregate())
    result=AkSharePitContextAdapter().get_company_cninfo_metrics(symbol="002371.SZ",as_of_date=TARGET)
    assert queries == [{"symbol":"002371","start_date":"19900101","end_date":"20260924"}]
    assert result["metrics"]["industry_name_match"] == "专用设备制造业"
    assert result["metrics"]["net_profit_yi"] == 0
    assert result["field_source"]["classification_source_interface"] == "p_stock2110"
    assert result["field_source"]["classification_effective_date"] == "2020-01-01"


def test_missing_csrc_does_not_substitute_sw_or_another_issuer(monkeypatch):
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo",
        lambda **_k: pd.DataFrame([membership("000001"), membership(standard="申银万国行业分类标准")]))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
        lambda **_k: pytest.fail("no company CSRC classification"))
    result=AkSharePitContextAdapter().get_company_cninfo_metrics(symbol="002371.SZ",as_of_date=TARGET)
    assert result["metrics"] == {}
    assert result["source_trace"][-1]["reason"] == "company_csrc_classification_unavailable"


def test_normal_runtime_uses_membership_without_calling_name_mapper(runtime,monkeypatch):
    import fetch_industry as native
    legacy=Mock(side_effect=AssertionError("primary succeeded; mapper must not run"))
    monkeypatch.setattr(native,"_cninfo_industry_metrics",legacy)
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo",
        lambda **_k: pd.DataFrame([membership()]))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
        lambda **_k: aggregate())
    result=runtime.collect("7_industry",ticker="002371.SZ",industry="半导体设备")
    assert result["data"]["cninfo_metrics"]["company_count"] == 405
    assert result["data"]["industry"] == "半导体设备"
    assert result["data"]["industry_pe"] == 105.6 and result["data"]["industry_pb"] == 12.93
    assert result["field_sources"]["cninfo_metrics"]["classification_method"] == "issuer_csrc_membership"
    assert result["field_sources"]["cninfo_metrics.company_count"]["provider"] == "cninfo.industry_pe"
    legacy.assert_not_called()


@pytest.mark.parametrize("failure",["exception","missing_classification","missing_metrics"])
def test_primary_failure_calls_existing_mapper_and_preserves_failure_trace(runtime,monkeypatch,failure):
    import fetch_industry as native
    order=[]
    def classification(**_k):
        order.append("company")
        if failure=="exception": raise ConnectionError("must-not-leak")
        return pd.DataFrame([] if failure=="missing_classification" else [membership()])
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo",classification)
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
                        lambda **_k: pd.DataFrame())
    def legacy(name):
        assert name=="半导体设备"
        order.append("mapper")
        return {"industry_name_match":"专用设备制造业","company_count":403,"data_date":"20260924"}
    monkeypatch.setattr(native,"_cninfo_industry_metrics",legacy)
    result=runtime.collect("7_industry",ticker="002371.SZ",industry="半导体设备")
    assert order==["company","mapper"]
    assert result["data"]["cninfo_metrics"]["company_count"]==403
    assert result["field_sources"]["cninfo_metrics"]["classification_method"]=="native_sw_to_csrc_mapping"
    assert any(t.get("source_id")=="cninfo.native_sw_csrc_mapping" for t in result["_source_trace"])
    assert "must-not-leak" not in repr(result)


def test_pipeline_lane_keeps_company_provenance_after_native_adapter_strips_metadata(runtime,monkeypatch):
    import fetch_industry as native
    pipeline=importlib.import_module("lib.pipeline.collect")
    import run_real_test
    monkeypatch.setattr(pipeline,"_mini_racer_disabled",lambda:False)
    monkeypatch.setattr(run_real_test,"_arm_mini_racer_sentinel",lambda *_a:None)
    monkeypatch.setattr(run_real_test,"_disarm_mini_racer_sentinel",lambda:None)
    monkeypatch.setattr(native,"_cninfo_industry_metrics",lambda *_a:pytest.fail("unexpected mapper"))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo",
        lambda **_k:pd.DataFrame([membership()]))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
        lambda **_k:aggregate())
    _,result,_=source_priority.run_pipeline_dimension(pipeline._run_fetcher_job,"7_industry","002371.SZ",
        {"0_basic":{"data":{"industry":"半导体设备"}}})
    assert result["data"]["cninfo_metrics"]["company_count"]==405
    assert result["field_sources"]["cninfo_metrics"]["classification_source_interface"]=="p_stock2110"
    assert result["_pipeline"]["quality"]=="full"


def test_concurrent_company_queries_do_not_mix_memberships(runtime,monkeypatch):
    import fetch_industry as native
    monkeypatch.setattr(native,"_cninfo_industry_metrics",lambda *_a:pytest.fail("unexpected mapper"))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_change_cninfo",
        lambda **k:pd.DataFrame([membership(k["symbol"],"专用设备制造业" if k["symbol"]=="002371" else "货币金融服务")]))
    monkeypatch.setattr("research_system.adapters.vendors.akshare_pit_context_adapter.ak.stock_industry_pe_ratio_cninfo",
        lambda **_k:pd.concat([aggregate(),aggregate("货币金融服务")]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        a,b=list(pool.map(lambda symbol:runtime.collect("7_industry",ticker=symbol,industry="半导体设备"),
                         ["002371.SZ","000001.SZ"]))
    assert a["data"]["cninfo_metrics"]["industry_name_match"]=="专用设备制造业"
    assert b["data"]["cninfo_metrics"]["industry_name_match"]=="货币金融服务"
    assert a["field_sources"]["cninfo_metrics"]["symbol"]=="002371"
    assert b["field_sources"]["cninfo_metrics"]["symbol"]=="000001"
