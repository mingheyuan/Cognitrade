"""Unit tests for Batch 2 fixes:
1. 10_valuation.dcf (reported TTM FCF = OCF - CapEx two-stage DCF + fallback when FCF <= 0)
2. 14_moat (CNINFO annual report 《核心竞争力分析》 + no fake default-5 score for unevidenced forces)
3. 5_chain.client_concentration (CNINFO annual report top-5 customer sales concentration)
"""
from __future__ import annotations

from datetime import date

from research_system.adapters.vendors.cninfo_annual_report import parse_annual_report_pages
from research_system.adapters.vendors.moat_annual_report_policy import (
    build_moat_from_annual_report,
    sanitize_moat_scores,
)
from research_system.adapters.vendors.tushare_numeric_enrichment import enrich_valuation
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import (
    _complete_chain_client_concentration,
)


class _StubQ:
    def __init__(self, target: date, responses: dict[str, list[dict]]):
        self.target = target
        self._responses = responses
        self.errors: list[dict] = []

    def rows(self, api: str, **_kwargs):
        return list(self._responses.get(api, []))


def test_dcf_uses_reported_ttm_fcf_when_positive():
    q = _StubQ(
        date(2026, 11, 28),
        {
            "cashflow": [
                {"ts_code": "002371.SZ", "ann_date": "20261030", "end_date": "20260930", "report_type": "1",
                 "n_cashflow_act": 5590839023.8, "c_pay_acq_const_fiolta": 1067368415.77},
                {"ts_code": "002371.SZ", "ann_date": "20260418", "end_date": "20251231", "report_type": "1",
                 "n_cashflow_act": 2133444577.85, "c_pay_acq_const_fiolta": 2261525919.3},
                {"ts_code": "002371.SZ", "ann_date": "20251031", "end_date": "20250930", "report_type": "1",
                 "n_cashflow_act": -2566434879.21, "c_pay_acq_const_fiolta": 546708515.11},
            ],
        },
    )
    res = enrich_valuation(q, "002371.SZ", {"shares_outstanding": 725689200.0, "price": 500.0})
    assert res["dcf_basis"]["model"] == "reported_fcf_ttm_two_stage_dcf"
    assert res["dcf_basis"]["financial_period"] == "2026-09-30"
    expected_fcf = (5590839023.8 - 1067368415.77) + (2133444577.85 - 2261525919.3) - (-2566434879.21 - 546708515.11)
    assert abs(res["dcf_basis"]["fcf_ttm_yuan"] - expected_fcf) < 1.0
    assert res["dcf"].startswith("¥")
    assert "dcf_sensitivity" in res


def test_dcf_falls_back_cleanly_to_income_proxy_when_ttm_fcf_negative():
    q = _StubQ(
        date(2026, 4, 20),
        {
            "cashflow": [
                {"ts_code": "002371.SZ", "ann_date": "20260418", "end_date": "20251231", "report_type": "1",
                 "n_cashflow_act": 2133444577.85, "c_pay_acq_const_fiolta": 2261525919.3},
            ],
            "income": [
                {"ts_code": "002371.SZ", "ann_date": "20260418", "end_date": "20251231", "report_type": "1",
                 "n_income_attr_p": 6000000000.0},
            ],
        },
    )
    res = enrich_valuation(q, "002371.SZ", {})
    assert res["dcf_basis"]["model"] == "native UZI simple_dcf"
    assert res["dcf_basis"]["fallback_reason"] == "reported_ttm_fcf_non_positive"
    assert res["dcf_basis"]["reported_ttm_fcf_yuan"] < 0


def test_annual_report_parser_extracts_core_competitiveness_and_client_concentration():
    pages = [
        "目录\n三、核心竞争力分析.......17\n",
        "三、核心竞争力分析\n"
        "1．持续高强度创新，筑牢技术核心壁垒\n"
        "截至2025年底，公司累计申请专利超11300件，授权专利超6500件，核心技术自主可控，位居国内前列。\n"
        "2．以客户为中心理念，实现生态化深度绑定\n"
        "公司通过深度绑定客户与认证壁垒，与大客户长期合作，持续完善平台化生态能力，龙头市场份额领先。\n"
        "四、主营业务分析\n其他内容",
        "8．主要销售客户和主要供应商情况\n"
        "前五名客户合计销售金额（元） 15,360,078,184.78\n"
        "前五名客户合计销售金额占年度销售总额比例 39.03%\n"
        "前五名客户销售额中关联方销售额占年度销售总额比例 0.00%\n"
        "公司前5 大客户资料\n"
        "1 客户一 5,004,725,620.38 12.72%\n"
        "2 客户二 4,428,546,147.19 11.25%\n"
        "合计 -- 15,360,078,184.78 39.03%\n"
        "前五名供应商合计采购金额占年度采购总额比例 12.30%\n",
    ]
    parsed = parse_annual_report_pages(
        pages,
        title="2025年年度报告",
        published_at="2026-04-18",
        url="https://static.cninfo.com.cn/finalpage/2026-04-18/1225122918.PDF",
    )
    assert parsed["core_competitiveness"]["found"] is True
    assert parsed["core_competitiveness"]["pages"] == [2]
    cc = parsed["client_concentration"]
    assert cc["top5_sales_ratio_pct"] == 39.03
    assert cc["top1_sales_ratio_pct"] == 12.72
    assert cc["top5_suppliers_ratio_pct"] == 12.3

    moat = build_moat_from_annual_report(parsed)
    assert moat["scores_available"] is True
    assert set(moat["scores"].keys()) == {"intangible", "switching", "network", "scale"}
    assert moat["scores_unassessed"] == []
    assert moat["intangible"] != "—"


def test_moat_sanitizer_removes_fake_default_5_for_unevidenced_dimensions():
    raw = {
        "scores": {"intangible": 7, "switching": 5, "network": 5, "scale": 6},
        "scores_evidence": {"intangible": True, "switching": False, "network": False, "scale": True},
        "scores_available": True,
    }
    cleaned = sanitize_moat_scores(raw)
    assert cleaned["scores"] == {"intangible": 7, "scale": 6}
    assert cleaned["scores_unassessed"] == ["switching", "network"]
    assert "默认5分" in cleaned["scores_note"]


def test_chain_client_concentration_helper_formats_and_attaches_provenance(monkeypatch):
    from research_system.adapters.vendors import cninfo_annual_report as mod
    monkeypatch.setattr(mod, "fetch_latest_annual_report", lambda *_a, **_kw: {
        "title": "2025年年度报告", "report_year": 2025, "published_at": "2026-04-18",
        "url": "https://static.cninfo.com.cn/test.PDF",
        "client_concentration": {
            "top5_sales_ratio_pct": 39.03, "top5_sales_amount_yuan": 15360078184.78,
            "top1_sales_ratio_pct": 12.72, "related_party_sales_ratio_pct": 0.0, "page": 34,
        },
    })
    out = _complete_chain_client_concentration({"data": {}}, "002371.SZ", as_of_date=date(2026, 9, 24))
    assert "39.03%" in out["data"]["client_concentration"]
    assert "12.72%" in out["data"]["client_concentration"]
    assert out["field_sources"]["client_concentration"]["provider"] == "cninfo_annual_report_chain"
