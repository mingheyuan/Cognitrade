"""Verify evidence selection, honest estimates and both collection entry points."""
from datetime import date
from time import monotonic
from types import SimpleNamespace

import pytest

from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import UziSourceSnapshotSkill
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.adapters.vendors import uzi_industry_evidence as evidence
from research_system.market_data.historical import capability_for_dimension

TARGET = date(2026, 9, 24)
URL = "https://static.cninfo.com.cn/finalpage/2026-07-30/example.PDF"
TEXT = ("预计2026年全球半导体设备行业销售额达到1659亿美元，同比增长23.2%。"
        "2026年中国半导体设备国产化率预计达到29%。")
_COLLECT_MATERIALS = evidence.collect_materials


@pytest.fixture(autouse=True)
def no_live_announcements(monkeypatch):
    monkeypatch.setattr(evidence, "_search_announcements", lambda *_a, **_k: {"results": [], "source_trace": []})


def _collect(text=TEXT):
    def search(**kwargs):
        assert "before:2026-09-25" in kwargs["query"]
        return {"results": [{"url": URL, "body": text}], "result_count": 1}
    return _COLLECT_MATERIALS("半导体设备", TARGET, deadline=monotonic()+5,
                                     search=search, read=lambda *_a, **_k: text)


def test_three_fields_use_material_and_keep_period_currency_geography_forecast():
    values, materials, trace = _collect()
    assert values["growth"]["value"] == "23.2%"
    assert values["tam"]["value"] == "1659 亿美元"
    assert values["penetration"]["value"] == "国产化率 29%"
    assert values["growth"]["geography"] == "global"
    assert values["penetration"]["geography"] == "CN"
    assert all(v["metric_status"] == "forecast" for v in values.values())
    original = {"data": {"industry": "半导体设备", "growth": "+18%/年", "industry_pe": 105.6}}
    result = evidence.complete_industry_result(original, as_of_date=TARGET, collect=lambda *_a, **_k: (values, materials, trace))
    assert result["data"]["growth"].startswith("23.2%（全球，2026年，预测")
    assert result["data"]["industry_pe"] == 105.6
    assert original["data"]["growth"] == "+18%/年"
    assert all(result["data"]["industry_field_status"][f]["status"] == "evidenced" for f in evidence.FIELDS)
    assert result["field_sources"]["tam"]["published_at"] == "2026-07-30"
    assert result["field_sources"]["tam"]["hypothesis"] is False


def test_partial_material_falls_back_per_field_and_separates_profit_growth():
    values, materials, trace = _collect("2026年全球半导体设备行业销售同比增长23.2%。")
    original = {"data": {"industry": "半导体设备", "growth": {
        "metric": "industry_aggregate_net_profit_yoy", "value_pct": 4.87}},
        "field_sources": {"growth.value_pct": "cninfo.industry_pe"}}
    result = evidence.complete_industry_result(original, as_of_date=TARGET, collect=lambda *_a, **_k: (values, materials, trace))
    data = result["data"]
    assert data["industry_profit_growth"]["value_pct"] == 4.87
    assert data["growth"].startswith("23.2%")
    assert "原生估计，无日期证据" in data["tam"]
    assert "原生估计，无日期证据" in data["penetration"]
    assert data["industry_field_status"]["tam"]["status"] == "estimated"
    assert result["field_sources"]["industry_profit_growth.value_pct"] == "cninfo.industry_pe"
    assert "growth.value_pct" not in result["field_sources"]


@pytest.mark.parametrize("text", [
    "2026年半导体设备公司营业收入同比增长60%，归属于母公司净利润增长70%。",
    "2026年中国半导体设备特殊涂层零部件市场规模12亿元，国产化率为12.4%。",
    "预计2028年全球半导体设备行业销售额2290亿美元，同比增长30%。",
])
def test_company_profit_segment_rate_and_future_period_never_replace_estimate(text):
    values = evidence.extract_values(text, "半导体设备", target=TARGET)
    assert "growth" not in values and "penetration" not in values
    if "2028" in text or "零部件" in text:
        assert "tam" not in values


def test_penetration_percent_does_not_become_growth_and_zero_is_valid():
    values = evidence.extract_values("2026年中国半导体设备行业增长，国产化率达到29%。", "半导体设备", target=TARGET)
    assert "growth" not in values
    values = evidence.extract_values("2026年全球半导体设备行业销售同比增长0%。", "半导体设备", target=TARGET)
    assert values["growth"]["value"] == "0%"
    values = evidence.extract_values("2026年全球半导体设备行业销售同比下降5%。", "半导体设备", target=TARGET)
    assert values["growth"]["value"] == "-5%"
    values = evidence.extract_values("Global semiconductor equipment sales forecast to reach $229 billion in 2028.", "半导体设备", target=TARGET)
    assert "tam" not in values


@pytest.mark.parametrize("period", ["第二季度", "上半年"])
def test_partial_year_billings_are_not_annual_growth_or_tam(period):
    text = f"2026年{period}全球半导体设备行业销售额405.3亿美元，同比增长23%。"
    assert evidence.extract_values(text, "半导体设备", target=TARGET) == {}


@pytest.mark.parametrize("url, expected", [
    ("https://static.cninfo.com.cn/finalpage/2026-09-25/x.PDF", "published_after_target"),
    ("https://www.semi.org/article", "publication_date_unverified"),
])
def test_publication_guard_does_not_trust_query_time_operators(url, expected):
    reads = []
    def read(row, **kwargs):
        reads.append(row["url"])
        return TEXT
    values, _, trace = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=lambda **_k: {"results": [{"url": url, "body": TEXT}]}, read=read)
    assert values == {}
    assert any(t.get("reason") == expected for t in trace)
    if expected == "published_after_target":
        assert reads == []


def test_publisher_header_date_is_recognized_without_using_body_economic_dates():
    from bs4 import BeautifulSoup
    header = BeautifulSoup('<div><span>来源：<span>SEMI中国</span></span><span>2026-07-15</span></div>'
                           '<p>预计2028年市场增长。</p>', 'html.parser')
    assert evidence._publisher_date(header) == "2026-07-15"
    body = BeautifulSoup('<p>报告比较2026-07-15的成交情况。</p>', 'html.parser')
    assert evidence._publisher_date(body) is None
    assert evidence._published({"published_at": "2026年7月15日"}) == date(2026, 7, 15)


def test_partial_search_snippet_reads_document_for_other_fields_and_survives_http_error():
    reads = []
    def read(row, **kwargs):
        reads.append(row["url"])
        return TEXT
    kwargs = dict(industry="半导体设备", target=TARGET, deadline=monotonic()+5,
        search=lambda **_k: {"results": [{"url": URL, "body": "2026年全球半导体设备行业销售同比增长23.2%。"}]})
    values, _, _ = evidence.collect_materials(**kwargs, read=read)
    assert set(values) == set(evidence.FIELDS) and reads == [URL]
    def fail(*_a, **_k):
        raise ConnectionError("credential-must-not-appear")
    values, _, trace = evidence.collect_materials(**kwargs, read=fail)
    assert set(values) == {"growth"}
    assert "credential-must-not-appear" not in repr(trace)


def test_search_errors_use_marked_estimates_unknown_industry_stays_missing():
    def collect(*_a, **_k):
        raise ConnectionError("credential-must-not-appear")
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备"}}, as_of_date=TARGET, collect=collect)
    assert all(result["data"]["industry_field_status"][f]["reason"] == "material_acquisition_failed" for f in evidence.FIELDS)
    assert all(result["field_sources"][f]["hypothesis"] for f in evidence.FIELDS)
    assert "credential-must-not-appear" not in repr(result)
    unknown = evidence.complete_industry_result({"data": {"industry": "无对应行业估计XYZ"}}, as_of_date=TARGET, collect=collect)
    assert all(unknown["data"][f] is None for f in evidence.FIELDS)


def test_exhausted_deadline_keeps_acquired_valuation_and_does_not_search():
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备", "industry_pe": 105.6}},
        as_of_date=TARGET, deadline=monotonic()-1, collect=lambda *_a, **_k: pytest.fail("deadline ignored"))
    assert result["data"]["industry_pe"] == 105.6
    assert result["_source_trace"][0]["reason"] == "request_deadline_exhausted"
    assert result is evidence.complete_industry_result(result, as_of_date=TARGET, collect=lambda *_a, **_k: pytest.fail("duplicate search"))


def test_direct_provider_priority_keeps_real_value_and_zero():
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备", "growth": 0, "tam": "100亿元"},
        "field_sources": {"growth": {"provider": "tushare_proxy.industry", "hypothesis": False}, "tam": "tushare.industry"}},
        as_of_date=TARGET, collect=lambda *_a, **_k: _collect())
    assert result["data"]["growth"] == 0
    assert result["data"]["tam"] == "100亿元"


@pytest.mark.parametrize("target", [None, TARGET])
def test_normal_and_historical_priority_search_before_slow_fallback(monkeypatch, target):
    from research_system.adapters.vendors import tushare_dimension_router as router
    order = []
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: {
        "data": {"industry": "半导体设备", "industry_pe": 105.6}, "source": "tushare_proxy",
        "_source": {"source_id": "tushare_proxy"}, "_pipeline": {"quality": "partial"}})
    def collect(*_a, **_k):
        order.append("search")
        return {}, [], []
    monkeypatch.setattr(evidence, "collect_materials", collect)
    def fallback():
        order.append("native")
        return {"data": {"industry_pe": 999, "cninfo_metrics": {"company_count": 405}}, "source": "cninfo"}
    result = source_priority.run_preferred_dimension("7_industry", "002371.SZ", fallback,
        as_of_date=target, settings=SimpleNamespace())
    assert order == ["search", "native"]
    assert result["data"]["industry_pe"] == 105.6
    assert result["data"]["cninfo_metrics"]["company_count"] == 405
    assert all("原生估计" in result["data"][f] for f in evidence.FIELDS)


def test_no_tushare_pack_still_uses_shared_policy_and_keeps_output(monkeypatch):
    from research_system.adapters.vendors import tushare_dimension_router as router
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    monkeypatch.setattr(evidence, "collect_materials", lambda *_a, **_k: _collect())
    skill = UziSourceSnapshotSkill()
    skill.snapshot_type = "industry"
    monkeypatch.setattr(skill, "_collect", lambda **_k: {"industry": "半导体设备", "availability": "available",
        "_source": {"provider_id": "akshare_cninfo_pit", "source_id": "cninfo.industry_change"}})
    facts = skill._collect_with_priority(query="北方华创", symbol="002371.SZ", dependencies={}, as_of_date=TARGET)
    assert facts["growth"].startswith("23.2%")
    assert facts["_uzi_raw_result"]["data"]["tam"].startswith("1659")
    assert facts["_field_sources"]["growth"]["provider"] == "industry_material_search"


def test_historical_capability_no_longer_excludes_material_fields():
    capability = capability_for_dimension("7_industry")
    assert set(evidence.FIELDS) <= set(capability.recoverable_fields)
    assert not set(evidence.FIELDS) & set(capability.current_only_fields)
