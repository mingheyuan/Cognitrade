from datetime import date, datetime, timedelta
from threading import Event
from time import monotonic
from unittest.mock import patch

import pandas as pd
import pytest

from research_system.adapters.vendors import akshare_margin_adapter as margin
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.tushare_signal_adapter import TuShareCapitalFlowAdapter
from research_system.runtime.platform.settings import Settings
from domain_packs.finance_ashare.skills.capital_flow_snapshot import skill as capital
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension


def calendar():
    start = date(2026, 1, 1)
    return tuple(d for i in range(365) if (d := start+timedelta(days=i)).weekday() < 5
                 and d != date(2026, 9, 25))


def szframe(**kwargs):
    return pd.DataFrame([{"证券代码": "000001", "融资余额": 999},
        {"证券代码": "002371", "证券简称": "北方华创", "融资余额": int(kwargs["date"][-2:])*100,
         "融资买入额": 10, "融券余额": 20, "融资融券余额": int(kwargs["date"][-2:])*100+20,
         "融券卖出量": 3, "融券余量": 5}])


def test_target_stock_history_and_publication_cutoff_with_real_column_names():
    with patch.object(margin, "_calendar", return_value=calendar()), patch.object(margin.ak, "stock_margin_detail_szse", side_effect=szframe) as api:
        result = margin.AkShareMarginAdapter().get_capital_flow_snapshot(symbol="002371.SZ",
            as_of_date=date(2026, 9, 24))
    rows = result["margin_recent"]
    assert len(rows) == 20 and {x["ts_code"] for x in rows} == {"002371.SZ"}
    assert rows[-1]["trade_date"] == "20260923" and rows[-1]["rzye"] == 2300
    assert rows[-1]["available_at"] == "2026-09-24T09:30:00+08:00"
    assert "20260924" not in {c.kwargs["date"] for c in api.call_args_list}
    assert result["margin_coverage"]["sequence_complete"]
    assert result["_field_provenance"]["margin_recent"]["source_interface"] == "stock_margin_detail_szse"
    assert result["_field_provenance"]["margin_trend"]["origin"] == "derived"


def test_holiday_weekend_and_intraday_cutoff_never_query_unpublished_session():
    with patch.object(margin, "_calendar", return_value=calendar()), patch.object(margin.ak, "stock_margin_detail_szse", side_effect=szframe) as api:
        result = margin.AkShareMarginAdapter().get_capital_flow_snapshot(symbol="002371.SZ",
            as_of_date=date(2026, 9, 28), cutoff_at=datetime(2026, 9, 28, 9, tzinfo=margin.SHANGHAI))
    assert result["margin_recent"][-1]["trade_date"] == "20260923"
    assert {c.kwargs["date"] for c in api.call_args_list}.isdisjoint({"20260924", "20260925", "20260926", "20260927", "20260928"})


def test_sse_dates_are_validated_and_missing_balance_columns_are_not_fabricated():
    frame = pd.DataFrame([{"信用交易日期":"20260922", "标的证券代码":"600519", "融资余额":999},
        {"信用交易日期":"20260923", "标的证券代码":"600519", "融资余额":100, "融资偿还额":2, "融券偿还量":3}])
    with patch.object(margin.ak,"stock_margin_detail_sse",return_value=frame):
        rows, audit = margin._daily("stock_margin_detail_sse", date(2026,9,23), "600519.SH")
    assert len(rows)==1 and rows[0]["rzye"]==100 and rows[0]["rzche"]==2
    assert "rqye" not in rows[0] and "rzrqye" not in rows[0]
    assert audit["rejected_target_rows"]==1


@pytest.mark.parametrize("failure",[False,True])
def test_empty_or_failed_day_is_not_zero_and_series_holes_are_reported(failure):
    def daily(**kwargs):
        if kwargs["date"]=="20260923":
            if failure: raise ValueError("bad response")
            return pd.DataFrame([{"证券代码":"000001","融资余额":99}])
        return szframe(**kwargs)
    with patch.object(margin,"_calendar",return_value=calendar()), patch.object(margin.ak,"stock_margin_detail_szse",side_effect=daily):
        result=margin.AkShareMarginAdapter().get_capital_flow_snapshot(symbol="002371.SZ",as_of_date=date(2026,9,24))
    assert len(result["margin_recent"])==19 and not result["margin_coverage"]["sequence_complete"]
    assert result["margin_recent"][-1]["trade_date"]=="20260922"
    assert result["margin_coverage"]["daily_queries"][-1]["status"] == ("request_failed" if failure else "target_not_observed")


def test_unverified_calendar_stops_queries():
    with patch.object(margin,"_calendar",return_value=(date(2025,12,31),)), patch.object(margin.ak,"stock_margin_detail_szse") as api:
        result=margin.AkShareMarginAdapter().get_capital_flow_snapshot(symbol="002371.SZ",as_of_date=date(2026,9,24))
    assert result["availability"]=="no_data" and "margin_recent" not in result
    api.assert_not_called()


def settings(tmp_path):
    return Settings.from_env(tmp_path).model_copy(update={"tushare_proxy_token":"test", "tushare_token":"test",
        "tushare_proxy_url":"https://proxy.example.test", "provider_policy_overrides":{"capital_flow":"efinance_capital_flow"}})


def observation():
    return {"margin_recent":[{"ts_code":"002371.SZ","trade_date":"20260923","rzye":100}],
            "margin_coverage":{"status":"available"},
            "_field_provenance":{"margin_recent":{"origin":"direct","source_interface":"stock_margin_detail_szse"}}}


def test_both_sources_fail_then_third_acquires_with_cutoff_even_with_old_override(tmp_path):
    calls=[]
    def unavailable(adapter, **kwargs):
        calls.append(adapter.source_id)
        raise ConnectionError("unavailable")
    cutoff=datetime(2026,9,24,9,tzinfo=margin.SHANGHAI)
    collector=capital.CapitalFlowSnapshotSkill(VendorProviderRegistry(settings(tmp_path)))
    collector.adapters={k:v for k,v in collector.adapters.items() if k in {"tushare_proxy_capital_flow","tushare_capital_flow","akshare_margin"}}
    def third(**kwargs):
        calls.append("akshare_margin")
        assert kwargs["cutoff_at"]==cutoff
        return observation()
    with patch.object(TuShareCapitalFlowAdapter,"get_capital_flow_snapshot",unavailable), patch.object(margin.AkShareMarginAdapter,"get_capital_flow_snapshot",side_effect=third):
        result=collector.run(query="资金流",symbol="002371.SZ",as_of_date=date(2026,9,24),cutoff_at=cutoff)
    assert calls==["tushare_proxy","tushare","akshare_margin"]
    assert result["field_sources"]["margin_recent"]["provider"]=="akshare_margin"
    assert result["fallback_applied"]


def test_preferred_margin_skips_third_and_keeps_same_source_trend(tmp_path):
    collector=capital.CapitalFlowSnapshotSkill(VendorProviderRegistry(settings(tmp_path)))
    collector.adapters={k:v for k,v in collector.adapters.items() if k in {"tushare_proxy_capital_flow","tushare_capital_flow","akshare_margin"}}
    with patch.object(TuShareCapitalFlowAdapter,"get_capital_flow_snapshot",return_value=observation()), patch.object(margin.AkShareMarginAdapter,"get_capital_flow_snapshot") as api:
        result=collector.run(query="资金流",symbol="002371.SZ")
    api.assert_not_called()
    assert result["field_sources"]["margin_recent"]["provider"]=="tushare_proxy_capital_flow"
    assert any(t.get("reason")=="preferred_field_available" for t in result["source_trace"])


def test_slow_preferred_sources_leave_budget_for_third(tmp_path):
    release=Event();collector=capital.CapitalFlowSnapshotSkill(VendorProviderRegistry(settings(tmp_path)))
    collector.adapters={k:v for k,v in collector.adapters.items() if k in {"tushare_proxy_capital_flow","tushare_capital_flow","akshare_margin"}}
    try:
        with patch.object(capital,"SOURCE_BUDGETS",{"tushare_proxy":0.25,"tushare":0.25,"akshare_margin":0.5}), patch.object(TuShareCapitalFlowAdapter,"get_capital_flow_snapshot",side_effect=lambda **kw: release.wait(2)), patch.object(margin.AkShareMarginAdapter,"get_capital_flow_snapshot",return_value=observation()):
            start=monotonic();result=collector.run(query="资金流",symbol="002371.SZ")
        assert monotonic()-start<1.5
        assert result["facts"]["margin_recent"] and result["source"]["provider_id"]=="akshare_margin"
    finally:
        release.set()


def test_full_native_route_uses_same_chain_and_blocks_old_all_market_slice(tmp_path):
    snapshot={"facts":{"availability":"no_data","margin_coverage":{"status":"sources_unavailable"}},
              "source":{"source_id":"akshare","provider_id":"akshare_margin"},"source_trace":[]}
    with patch.object(capital.CapitalFlowSnapshotSkill,"run",return_value=snapshot):
        result=run_preferred_dimension("12_capital_flow","002371.SZ",
            lambda:{"data":{"margin_recent":[{"证券代码":"000001","融资余额":999}],"main_5d":"+1亿"},"source":"native"},
            settings=settings(tmp_path))
    assert not result["data"].get("margin_recent")
    assert result["data"]["main_5d"]=="+1亿"


def test_hk_keeps_native_path_instead_of_becoming_an_ashare_margin_query(tmp_path):
    with patch.object(capital.CapitalFlowSnapshotSkill,"run") as collect:
        result=run_preferred_dimension("12_capital_flow","00700.HK",
            lambda:{"data":{"south_bound_eligibility":"沪+深"},"source":"native_hk"},
            settings=settings(tmp_path))
    collect.assert_not_called()
    assert result["data"]["south_bound_eligibility"]=="沪+深"
