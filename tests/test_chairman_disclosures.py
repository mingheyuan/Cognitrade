"""Dated disclosure evidence, source order, and no-change/missing boundaries."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import pytest

from research_system.adapters.vendors import chairman_disclosures as chairman
from research_system.adapters.tushare import router
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.market_data.collection_reuse import can_reuse_existing
from research_system.market_data.native_field_contracts import native_field_quality

TARGET = date(2026, 9, 24)
TICKER = "002371.SZ"


def fixture(target=TARGET, elected="张三"):
    docs = [
        {"id": "1", "title": "2025年年度报告", "published_at": "2026-04-18",
         "pages": ["测试公司\n姓名 性别 年龄 职务\n张三 男 60 董事长、总经理 现任 2019 年12 月06 日 至今"]},
        {"id": "2", "title": "第九届董事会第一次会议决议公告", "published_at": "2026-05-12",
         "pages": [f"测试公司2026年5月11日下午会议如期召开。关于选举公司第九届董事会董事长的议案，选举{elected}先生为公司第九届董事会董事长。"]},
        {"id": "3", "title": "第九届董事会第五次会议决议公告", "published_at": "2026-08-26",
         "pages": [f"测试公司会议由董事长{elected}先生主持。"]},
    ]
    for d in docs:
        d.update(url=f"https://static.cninfo.com.cn/finalpage/{d['published_at']}/{d['id']}.PDF", sha256="test")
    rows = [{k:v for k,v in d.items() if k!='pages'} for d in docs]
    return {"complete":True,"count":len(rows),"start":(target-timedelta(days=365)).isoformat(),
            "end":target.isoformat(),"issuer":"测试公司","announcements":rows}, docs


def analyze(catalog=None, docs=None, target=TARGET):
    if catalog is None:
        catalog, docs = fixture(target)
    return chairman.analyze_documents(catalog, docs, target)


@pytest.mark.parametrize("target", [TARGET, date(2026,10,23)])
def test_no_change_is_evidenced_value_not_empty_or_missing(target):
    result = analyze(target=target)
    assert result["chairman_coverage"]["change_count"] == 0
    assert result["chairman_coverage"]["reappointment_count"] == 1
    assert result["chairman_coverage"]["complete_history_claimed"] is False
    assert "chairman_turnover" not in native_field_quality("11_governance", result)["data_gaps"]
    assert result["chairman_disclosure_evidence"]


def test_actual_personnel_change_is_distinct_from_reelection():
    catalog, docs = fixture(elected="李四")
    result = analyze(catalog, docs)
    assert result["chairman_turnover"] == [{"from":"张三","to":"李四","effective_date":"2026-05-11",
                                            "ann_date":"2026-05-12","announcement_id":"2"}]
    assert result["chairman_coverage"]["change_count"] == 1


@pytest.mark.parametrize("case", ["truncated_catalog","missing_document","future_document","wrong_issuer",
                                 "no_baseline","stale_confirmation","resignation","resign_duties","unknown_election"])
def test_incomplete_or_ambiguous_evidence_never_becomes_zero(case):
    catalog, docs = fixture()
    if case == "truncated_catalog": catalog["complete"] = False
    elif case == "missing_document": docs.pop()
    elif case == "future_document": docs[-1]["published_at"] = "2026-09-25"
    elif case == "wrong_issuer": docs[-1]["pages"] = ["其他公司会议由董事长张三先生主持"]
    elif case == "no_baseline": docs[0]["pages"] = ["测试公司现任董事长张三"]
    elif case == "stale_confirmation": docs[-1]["published_at"] = "2026-06-25"
    elif case == "resignation": docs[-1]["pages"] = ["测试公司董事长张三辞职"]
    elif case == "resign_duties": docs[-1]["pages"] = ["测试公司董事长张三先生辞去职务"]
    elif case == "unknown_election": docs[1]["pages"] = ["测试公司关于选举公司第九届董事会董事长的议案。由新的人选担任。"]
    assert "chairman_turnover" not in analyze(catalog, docs)


def test_vice_and_executive_departures_do_not_count_as_chairman_changes():
    catalog, docs = fixture()
    docs[-1]["pages"][0] += "副董事长王五辞职。唐六辞去高级副总裁职务。"
    assert analyze(catalog, docs)["chairman_coverage"]["change_count"] == 0


def test_empty_successful_catalog_cannot_prove_no_turnover():
    catalog, _ = fixture()
    catalog.update(count=0,announcements=[])
    assert "chairman_turnover" not in analyze(catalog, [])


def test_conflicting_tushare_terms_must_continue_fallback_instead_of_picking_a_name():
    from research_system.adapters.tushare.research import enrich_governance
    rows=[{"ts_code":TICKER,"name":name,"title":"董事长","begin_date":day,"ann_date":day}
          for name,day in [("张三","20220101"),("李四","20260101"),("王五","20260101")]]
    q=SimpleNamespace(target=TARGET,rows=lambda *a,**kw:rows)
    result=enrich_governance(q,TICKER,True,{})
    assert "chairman_turnover" not in result
    assert result["chairman_coverage"]["ambiguous_term_starts"]==["2026-01-01"]


def test_general_personnel_change_notice_is_required_even_without_chairman_in_title():
    catalog,docs=fixture()
    catalog["announcements"].append({"id":"4","title":"关于董事及高级管理人员变动的公告"})
    catalog["count"]+=1
    assert "chairman_turnover" not in analyze(catalog, docs)


def test_election_summary_roster_is_not_a_second_change_or_second_reelection():
    catalog,docs=fixture()
    d={"id":"4","title":"关于董事会完成换届选举的公告","published_at":"2026-05-12",
       "url":"https://static.cninfo.com.cn/finalpage/2026-05-12/4.PDF","sha256":"test",
       "pages":["测试公司选举产生了第九届董事会董事长。公司第九届董事会组成情况：非独立董事：张三先生（董事长）、李四先生（副董事长）。"]}
    docs.append(d);catalog["announcements"].append({k:v for k,v in d.items() if k!='pages'});catalog["count"]+=1
    result=analyze(catalog,docs)
    assert result["chairman_coverage"]["change_count"]==0
    assert result["chairman_coverage"]["reappointment_count"]==1


@pytest.mark.parametrize("marker,value,expected", [(None,None,False),(chairman.POLICY,None,True),(None,"未变更",True)])
def test_explicit_collection_refreshes_legacy_missing_chairman(marker,value,expected):
    from research_system.market_data.collection import MarketDataCollectionCoordinator
    from research_system.adapters.vendors.controller_pledge import POLICY
    coordinator=object.__new__(MarketDataCollectionCoordinator)
    raw={"controller_pledge_coverage":{"policy":POLICY},"chairman_source_policy":marker,"chairman_turnover":value}
    snapshot=SimpleNamespace(payload_json={"raw":raw},status="available",query_manifest_json={"collection_outcome":"partial"})
    actual=can_reuse_existing(coordinator, SimpleNamespace(eligible=True,degraded=False),snapshot,
        dimension="11_governance",historical=True,as_of_date=TARGET,mode="missing_or_stale")
    assert actual is expected


def settings():
    return SimpleNamespace(tushare_proxy_token="proxy",tushare_token="official",tushare_proxy_url="https://example.invalid",
                           tushare_request_timeout_seconds=1)


@pytest.mark.parametrize("historical", [True, False])
def test_slow_tushare_sources_leave_full_disclosure_review_budget(monkeypatch, historical):
    from domain_packs.finance_ashare.tools import snapshot_collector as collector
    from research_system.adapters.vendors import uzi_request_timeout as budget
    clock = [100.0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    monkeypatch.setattr(router, "monotonic", lambda: clock[0])
    monkeypatch.setattr(router, "create_tushare_client", lambda *a, source_id, **k: SimpleNamespace(source=source_id))
    cat, docs = fixture()
    limits = []
    def governance(q, *_):
        limits.append(q.deadline - clock[0])
        clock[0] = q.deadline
        return {}
    def catalog(*a, deadline, **kw):
        assert deadline - chairman.time.monotonic() > 89
        return cat
    class Clock:
        @staticmethod
        def now(_tz): return datetime(2026, 9, 24)
    monkeypatch.setattr(router, "datetime", Clock)
    monkeypatch.setattr(router, "collect_governance", governance)
    monkeypatch.setattr(chairman, "get_catalog", catalog)
    monkeypatch.setattr(chairman, "read_document", lambda row, **kw: next(d for d in docs if d["id"] == row["id"]))
    # This same collector budget is used by current and historical skills.
    with budget.uzi_request_timeout_scope(total_timeout_seconds=collector._uzi_per_fetcher_timeout_seconds("governance")):
        result = router.collect_preferred_dimension("11_governance", TICKER, settings=settings(),
                    as_of_date=TARGET if historical else None)
    assert limits == [45, 30]
    assert result["data"]["chairman_coverage"]["change_count"] == 0


@pytest.mark.parametrize("historical", [True, False])
def test_collection_scheduler_passes_governance_budget_to_outer_worker(monkeypatch, historical):
    from domain_packs.finance_ashare.tools import snapshot_collector as collector
    calls = []
    def worker(**kwargs):
        calls.append(kwargs)
        return {"snapshot_type":"governance", "symbol":TICKER, "facts":{}}
    monkeypatch.setattr(collector, "initialize_akshare_js_runtime", lambda: None)
    monkeypatch.setattr(collector, "_run_snapshot_skill_with_deadline", worker)
    monkeypatch.setattr(collector, "_save_snapshot_cache", lambda **kw: None)
    monkeypatch.setattr(collector, "_bind_historical_failure", lambda result, **kw: result)
    collector._collect_snapshots(query="governance outer budget", symbols=[TICKER],
        snapshot_types=["governance"], provider_registry=object(), as_of_date=TARGET if historical else None)
    assert len(calls) == 1
    assert calls[0]["timeout_seconds"] == 180
    assert calls[0]["as_of_date"] == (TARGET if historical else None)


@pytest.mark.parametrize("historical", [True,False])
def test_source_order_and_atomic_official_observation(monkeypatch, historical):
    calls=[]
    class Clock:
        @staticmethod
        def now(_tz): return datetime(2026,9,24)
    monkeypatch.setattr(router,"datetime",Clock)
    monkeypatch.setattr(router,"create_tushare_client",lambda *args,source_id,**kwargs: SimpleNamespace(source=source_id))
    def governance(q,*_):
        calls.append(q.client.source)
        return ({"chairman_terms":[{"name":"old proxy"}],"chairman_coverage":{"source":"proxy"}}
                if q.client.source=="tushare_proxy" else
                {"chairman_turnover":[{"from":"A","to":"B"}],"chairman_terms":[{"name":"B"}],"chairman_coverage":{"source":"official"}})
    monkeypatch.setattr(router,"collect_governance",governance)
    monkeypatch.setattr(chairman,"get_catalog",lambda *a,**k: pytest.fail("CNInfo should not override TuShare success"))
    result=router.collect_preferred_dimension("11_governance",TICKER,settings=settings(),as_of_date=TARGET if historical else None)
    assert calls==["tushare_proxy","tushare"]
    assert result["data"]["chairman_terms"]==[{"name":"B"}]
    assert result["data"]["chairman_coverage"]=={"source":"official"}


@pytest.mark.parametrize("historical", [True,False])
def test_cninfo_between_tushare_and_native_and_failure_continues(monkeypatch,historical):
    for failed in (False,True):
        calls=[]
        cat,docs=fixture()
        monkeypatch.setattr(router,"create_tushare_client",lambda *args,source_id,**kwargs: SimpleNamespace(source=source_id))
        def governance(q,*_):
            calls.append(q.client.source)
            return {"chairman_terms":[{"name":"old"}],"chairman_coverage":{"complete_history_claimed":False}}
        monkeypatch.setattr(router,"collect_governance",governance)
        class Clock:
            @staticmethod
            def now(_tz): return datetime(2026,9,24)
        monkeypatch.setattr(router,"datetime",Clock)
        def catalog(*a,**kw):
            calls.append("cninfo")
            if failed: raise TimeoutError("private token must not leak")
            return cat
        monkeypatch.setattr(chairman,"get_catalog",catalog)
        monkeypatch.setattr(chairman,"read_document",lambda row,**kw: next(d for d in docs if d["id"]==row["id"]))
        def fallback():
            calls.append("native")
            return {"data":{"insider_trades_1y":[{"name":"other"}],"chairman_coverage":{"wrong":"mixed"}},"source":"akshare"}
        result=source_priority.run_preferred_dimension("11_governance",TICKER,fallback,
                                                       settings=settings(),as_of_date=TARGET if historical else None)
        assert calls==["tushare_proxy","tushare","cninfo","native"]
        assert ("chairman_turnover" in result["data"]) is not failed
        assert "wrong" not in result["data"]["chairman_coverage"]
        assert "private token" not in repr(result)


def test_cninfo_runs_without_tushare_credentials(monkeypatch):
    cat,docs=fixture()
    s=settings(); s.tushare_proxy_token=s.tushare_token=""
    monkeypatch.setattr(chairman,"get_catalog",lambda *a,**k:cat)
    monkeypatch.setattr(chairman,"read_document",lambda row,**kw:next(d for d in docs if d["id"]==row["id"]))
    result=router.collect_preferred_dimension("11_governance",TICKER,settings=s,as_of_date=TARGET)
    assert result["_source"]["source_id"]=="cninfo"
    assert result["field_sources"]["chairman_turnover"]["provider"]==chairman.PROVIDER


@pytest.mark.parametrize("historical", [True,False])
def test_cninfo_primary_survives_pack_projection_without_tushare(monkeypatch, historical):
    from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import GovernanceSnapshotSkill
    cat,docs=fixture()
    s=settings();s.tushare_proxy_token=s.tushare_token=""
    class Clock:
        @staticmethod
        def now(_tz): return datetime(2026,9,24)
    monkeypatch.setattr(router,"datetime",Clock)
    monkeypatch.setattr(chairman,"get_catalog",lambda *a,**k:cat)
    monkeypatch.setattr(chairman,"read_document",lambda row,**kw:next(d for d in docs if d["id"]==row["id"]))
    skill=GovernanceSnapshotSkill(SimpleNamespace(settings=s))
    monkeypatch.setattr(skill,"_collect",lambda **kw:{"availability":"available","_source":{"source_id":"akshare"},
                                                   "insider_trades_1y":[{"holder_name":"其他人"}]})
    facts=skill._collect_with_priority(query="test",symbol=TICKER,dependencies={},as_of_date=TARGET if historical else None)
    assert facts["_uzi_raw_result"]["data"]["chairman_coverage"]["change_count"]==0
    assert "chairman_turnover" not in native_field_quality("11_governance",facts)["data_gaps"]


def test_catalog_requires_complete_pages_and_exact_issuer():
    class Response:
        content=b"receipt"
        def __init__(self,data): self.data=data
        def raise_for_status(self): pass
        def json(self): return self.data
    class Session:
        def get(self,*a,**k): return Response({"stockList":[{"code":"002371","orgId":"test","zwjc":"测试公司"}]})
        def post(self,*a,**kw):
            assert kw["data"]["searchkey"]=="" and kw["data"]["stock"]=="002371,test"
            row={"announcementId":"1","announcementTitle":"公告","secCode":self.code,
                 "adjunctUrl":"finalpage/2026-09-24/1.PDF","announcementTime":1790208000000}
            return Response({"announcements":[row],"totalAnnouncement":self.total})
    s=Session();s.code="002371";s.total=1
    result=chairman.get_catalog(TICKER,TARGET,deadline=monotonic()+10,session=s)
    assert result["complete"] and result["count"]==1
    s.code="000001"
    with pytest.raises(ValueError): chairman.get_catalog(TICKER,TARGET,deadline=monotonic()+10,session=s)
    s.code="002371";s.total=2
    with pytest.raises(ValueError): chairman.get_catalog(TICKER,TARGET,deadline=monotonic()+10,session=s)
