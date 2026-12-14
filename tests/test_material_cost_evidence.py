from datetime import date
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace

import pandas as pd
import pytest

from research_system.adapters.vendors import uzi_material_cost_evidence as module

TARGET = date(2026, 9, 24)
EMPTY_SETTINGS = SimpleNamespace(tushare_proxy_token=None, tushare_token=None, tushare_proxy_url=None)
PAGE = """公司2025年年度报告
5．营业成本构成
单位：元
行业分类 项目
2025 年 2024 年
金额 占营业成本比重 金额 占营业成本比重
电子工艺装备
材料费 60.
00 60.00% 50.00 50.00%
人工费 20.00 20.00% 30.00 30.00%
小计 80.00 80.00% 80.00 80.00%
电子元器件
材料费 10.00 10.00% 10.00 10.00%
人工费 10.00 10.00% 10.00 10.00%
小计 20.00 20.00% 20.00 20.00%
其他业务成本 0.00 0.00% 0.00 0.00%
6．报告期合并范围
"""
DOC = {"title": "公司：2025年年度报告", "security_code": "002371", "issuer": "公司",
       "url": "https://static.cninfo.com.cn/finalpage/2026-04-18/1225122918.PDF",
       "published_at": "2026-04-18", "announcement_id": "1225122918",
       "provider_id": "cninfo_announcement_fulltext", "catalog_receipt_sha256": "listing-hash"}


def read(row, *, deadline):
    return [(33, PAGE)], {"document_sha256": "pdf-hash", "document_pages_total": 33,
                         "document_pages_read": 33, "document_text_truncated": False}


def notice(code, target, *, deadline):
    assert code == "002371"
    return {"results": [DOC], "source_trace": [{"provider_id": "cninfo", "status": "available"}]}


def test_material_rows_and_subtotals_use_current_column_only():
    table = module.parse_cost_table([(33, PAGE)], year=2025)
    assert table["material_cost_cny"] == Decimal("70.00")
    assert table["pdf_operating_cost_cny"] == Decimal("100.00")
    assert table["pages"] == [33]


@pytest.mark.parametrize("page,year", [
    (PAGE.replace("营业成本构成", "存货分类"), 2025),
    (PAGE.replace("占营业成本比重", "占本业务成本比重"), 2025),
    (PAGE, 2024),
    (PAGE.replace("单位：元", ""), 2025),
    (PAGE.replace("60.00%", "160.00%"), 2025),
    (PAGE.replace("人工费 20.00", "材料费 60.00 60.00%\n人工费 20.00"), 2025),
])
def test_ambiguous_unlabelled_or_wrong_period_tables_are_not_cost_evidence(page, year):
    assert module.parse_cost_table([(33, page)], year=year) is None


@pytest.mark.parametrize("change", [
    {"security_code": "600000"}, {"published_at": "2026-10-01"},
    {"url": "https://example.com/report.pdf"},
    {"url": "https://static.cninfo.com.cn/finalpage/2026-04-19/1225122918.PDF"},
    {"announcement_id": "000"}, {"title": "公司：2025年年度报告摘要"},
    {"title": "公司：2026年年度报告"},
])
def test_issuer_publication_and_attachment_identity_are_checked(change):
    assert module._eligible_document({**DOC, **change}, "002371", TARGET) is None


def test_pdf_subtotals_can_supply_ratio_without_tushare_permissions():
    acquired, docs, trace = module.collect_cost_share("002371.SZ", TARGET,
        settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=notice, read=read)
    assert acquired["cost_share"] == "材料费占营业成本约70.00%（2025年度）"
    assert acquired["cost_share_details"]["denominator_source"] == "cninfo.cost_table_subtotals"
    assert docs[0]["document_sha256"] == "pdf-hash"
    assert trace[-1]["status"] == "available"


def test_segment_share_is_not_mislabelled_company_share():
    def segment_read(*args, **kwargs):
        pages, receipt = read(*args, **kwargs)
        return [(33, PAGE.replace("60.00%", "75.00%"))], receipt
    acquired, _, trace = module.collect_cost_share("002371.SZ", TARGET,
        settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=notice, read=segment_read)
    assert acquired is None
    assert trace[-1]["error_type"] == "ValueError"


def test_tushare_denominator_matches_pdf_and_newer_adjustment_cannot_overwrite():
    class Client:
        def set_timeout(self, value): pass
        def query(self, api, **kwargs):
            if api == "anns_d": raise PermissionError("token=never-record-this")
            return pd.DataFrame([{"ts_code": "002371.SZ", "ann_date": "20260418",
                "f_ann_date": "20260418", "end_date": "20251231", "report_type": "1", "oper_cost": 100}])
    from unittest.mock import patch
    with patch.object(module, "_clients", return_value=iter([("tushare_proxy", Client())])):
        acquired, docs, trace = module.collect_cost_share("002371.SZ", TARGET,
            settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=notice, read=read)
    assert acquired["cost_share_details"]["denominator_source"] == "tushare_proxy.income"
    assert "never-record-this" not in repr(trace)
    assert docs[0]["published_at"] <= TARGET.isoformat()


@pytest.mark.parametrize("ann_date,cost", [("20261001", 100), ("20260418", 99)])
def test_future_or_mismatched_financial_denominator_uses_original_report(ann_date, cost, monkeypatch):
    class Client:
        def set_timeout(self, value): pass
        def query(self, api, **kwargs):
            if api == "anns_d": return pd.DataFrame()
            return pd.DataFrame([{"ts_code": "002371.SZ", "ann_date": ann_date,
                "end_date": "20251231", "report_type": "1", "oper_cost": cost}])
    monkeypatch.setattr(module, "_clients", lambda *_: iter([("tushare_proxy", Client())]))
    acquired, _, _ = module.collect_cost_share("002371.SZ", TARGET,
        settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=notice, read=read)
    assert acquired["cost_share_details"]["denominator_source"] == "cninfo.cost_table_subtotals"
    assert acquired["cost_share_details"]["value_pct"] == 70


def test_zero_material_cost_is_a_valid_observation():
    def zero_read(*args, **kwargs):
        _, receipt = read(*args, **kwargs)
        return [(33, PAGE.replace("60.\n00 60.00%", "0.00 0.00%").replace("10.00 10.00%", "0.00 0.00%"))], receipt
    acquired, _, _ = module.collect_cost_share("002371.SZ", TARGET,
        settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=notice, read=zero_read)
    assert acquired["cost_share_details"]["value_pct"] == 0


@pytest.mark.parametrize("historical", [False, True])
def test_shared_priority_boundary_completes_before_slow_native_fallback(monkeypatch, historical):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
    from research_system.adapters.vendors import tushare_dimension_router as router
    order = []
    original_collect = module.collect_cost_share
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: {
        "data": {"core_material": "铜", "price_history_12m": [1, 2]},
        "source": "tushare_proxy_materials", "_source": {"source_id": "tushare_proxy"},
        "_pipeline": {"quality": "partial"}})
    def collect(symbol, target, **kwargs):
        order.append("disclosure")
        return original_collect(symbol, target, settings=EMPTY_SETTINGS,
            deadline=monotonic()+10, notice_search=notice, read=read)
    monkeypatch.setattr(module, "collect_cost_share", collect)
    def fallback():
        order.append("native")
        return {"data": {"cost_share": "—", "core_material": "低优先级"}}
    result = source_priority.run_preferred_dimension("8_materials", "002371.SZ", fallback,
        settings=EMPTY_SETTINGS, as_of_date=TARGET if historical else None)
    assert order == ["disclosure", "native"]
    assert result["data"]["cost_share_details"]["value_pct"] == 70
    assert result["data"]["core_material"] == "铜"
    assert result["field_sources"]["cost_share"]["hypothesis"] is False


def test_completion_is_idempotent_and_preserves_other_material_fields():
    calls = []
    def collect(*args, **kwargs):
        calls.append(1)
        return None, [], []
    result = {"data": {"core_material": "铜", "price_trend": "+2%"}, "source": "original"}
    once = module.complete_materials_result(result, "002371.SZ", as_of_date=TARGET,
        settings=EMPTY_SETTINGS, collect=collect)
    twice = module.complete_materials_result(once, "002371.SZ", as_of_date=TARGET,
        settings=EMPTY_SETTINGS, collect=collect)
    assert calls == [1]
    assert twice is once and result["data"] == {"core_material": "铜", "price_trend": "+2%"}


@pytest.mark.parametrize("success", [False, True])
def test_historical_skill_retains_cost_completion_without_tushare_and_keeps_failure_unavailable(monkeypatch, success):
    from domain_packs.finance_ashare.skills.uzi_source_snapshot import skill as source
    from research_system.adapters.vendors import tushare_dimension_router as router
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    def collect(symbol, target, **kwargs):
        if not success:
            return None, [], []
        return original_collect(symbol, target, settings=EMPTY_SETTINGS,
            deadline=monotonic()+10, notice_search=notice, read=read)
    original_collect = module.collect_cost_share
    monkeypatch.setattr(module, "collect_cost_share", collect)
    skill = source.MaterialsSnapshotSkill()
    original = {"core_material": None, "materials_detail": [], "availability": "data_gap",
                "data_gap": ["materials_provider_missing"]}
    monkeypatch.setattr(skill, "_collect", lambda **kwargs: original)
    result = skill._collect_with_priority(query="test", symbol="002371.SZ", dependencies={}, as_of_date=TARGET)
    if success:
        assert result["cost_share_details"]["value_pct"] == 70
        assert result["_field_sources"]["cost_share"]["origin"] == "derived"
        assert result["availability"] == "available"
    else:
        assert result["availability"] == "data_gap"
        assert "material_cost_evidence_policy" not in result


def test_newer_report_without_cost_table_continues_to_older_disclosed_period():
    half = {**DOC, "title": "公司：2026年半年度报告", "published_at": "2026-08-26",
            "url": "https://static.cninfo.com.cn/finalpage/2026-08-26/1225501903.PDF",
            "announcement_id": "1225501903"}
    def search(*args, **kwargs):
        return {"results": [DOC, half], "source_trace": []}
    def read_reports(row, **kwargs):
        pages, receipt = read(row, **kwargs)
        return ([(20, "营业成本与材料存货；不包含成本构成")], receipt) if "半年度" in row["title"] else (pages, receipt)
    acquired, _, trace = module.collect_cost_share("002371.SZ", TARGET,
        settings=EMPTY_SETTINGS, deadline=monotonic()+10, notice_search=search, read=read_reports)
    assert acquired["cost_share_details"]["period_end"] == "2025-12-31"
    assert any(row["status"] == "no_usable_cost_table" for row in trace)


def test_expired_deadline_never_starts_network():
    def forbidden(*args, **kwargs):
        pytest.fail("expired request started disclosure acquisition")
    result = module.complete_materials_result({"data": {"core_material": "铜"}}, "002371.SZ",
        as_of_date=TARGET, settings=EMPTY_SETTINGS, deadline=monotonic()-1, collect=forbidden)
    assert result["_source_trace"][-1]["status"] == "timeout"
