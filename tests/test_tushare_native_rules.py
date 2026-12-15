from copy import deepcopy
from datetime import date

import pytest

from research_system.adapters.tushare.native_rules import (
    MACRO_FIELDS,
    macro_evidence_status,
    native_event_signals,
    native_macro_signals,
    native_policy_signals,
    trusted_snippet,
)
from research_system.adapters.vendors.tushare_context_adapter import (
    collect_context_dimension,
)
from research_system.adapters.vendors.tushare_text_adapter import (
    collect_macro_evidence,
    collect_text_dimension,
)


class Queries:
    target = date(2026, 9, 24)

    def __init__(self, **responses):
        self.responses = responses
        self.calls, self.errors, self.queries = [], [], []

    def rows(self, api, **params):
        self.calls.append((api, params))
        response = self.responses.get(api, [])
        return deepcopy(response(params) if callable(response) else response)


@pytest.mark.parametrize("rows", [[], None, [{"error": "timeout"}],
    [{"title": "只有标题", "url": "https://www.pbc.gov.cn/test"}],
    [{"body": "货币政策材料。", "url": "https://pbc.gov.cn.attacker.example/test"}]])
def test_macro_empty_material_overrides_native_neutral_without_mutating_source(rows):
    original = {"data": {"rate_cycle": "中性（2026 货币政策）", "web_search_snippets": {"rate_cycle": rows}},
                "_pipeline": {"quality": "full"}}
    before = deepcopy(original)
    result = macro_evidence_status(original)
    assert all(result["data"][key] == "证据不足" for key in MACRO_FIELDS)
    assert result["_pipeline"]["quality"] == "partial"
    assert result["_pipeline"]["data_gaps"] == list(MACRO_FIELDS)
    assert original == before


def test_macro_evidenced_neutral_is_present_and_numeric_series_does_not_fill_other_fields():
    from research_system.adapters.vendors.tushare_dimension_router import has_data
    from research_system.market_data.native_field_contracts import native_field_quality
    original = {"data": {"rate_cycle": "中性（2026 货币政策）",
        "observations": [{"date": "2026-09-24", "metric": "Shibor", "value": 1.2}],
        "web_search_snippets": {"rate_cycle": [{"body": "货币政策情况。", "url": "https://www.pbc.gov.cn/test"}]}}}
    result = macro_evidence_status(original)
    assert result["data"]["rate_cycle"] == original["data"]["rate_cycle"]
    assert result["data"]["observations"] == original["data"]["observations"]
    quality = native_field_quality("3_macro", {"raw": result["data"]})
    assert quality["present_fields"] == ["rate_cycle"]
    assert len(quality["missing_optional"]) == 4
    assert has_data(result["data"]["rate_cycle"])
    assert not has_data(result["data"]["growth_momentum"])


def test_similar_stocks_replays_native_candidate_order_and_heuristic_on_visible_quotes():
    def valuations(params):
        code = params["ts_code"]
        pe = 100 if code == "002371.SZ" else 50
        return [{"ts_code": code, "trade_date": "20260925", "close": 9999, "pe_ttm": 9999},
                {"ts_code": code, "trade_date": "20260924", "close": 50, "pe_ttm": pe, "total_mv": 1e6}]
    def names(params):
        return [{"name": "Visible " + params["ts_code"], "ann_date": "20200101", "start_date": "20200101"},
                {"name": "Future", "ann_date": "20260925", "start_date": "20200101"}]
    q = Queries(index_member_all=[{"ts_code": "002371.SZ", "l3_code": "L3", "l3_name": "半导体设备", "in_date": "20200101"}],
                daily_basic=valuations, namechange=names,
                daily=[{"trade_date": "20260924", "pct_chg": 0}])
    result = collect_context_dimension("similar_stocks", q, "002371.SZ", historical=True)
    assert [row["code"] for row in result["similar_stocks"]] == ["688981.SH", "603986.SH", "688012.SH", "688008.SH"]
    assert result["peers_attempted"] == 6  # native list size, including target
    assert all(row["price"] == 50 and row["pe_ttm"] == 50 and row["change_pct"] == 0 for row in result["similar_stocks"])
    assert all(row["similarity"] == "75%" for row in result["similar_stocks"])
    assert result["similar_stocks"][0]["url"] == "https://xueqiu.com/S/SH688981"
    assert all("Future" not in row["name"] for row in result["similar_stocks"])
    assert all(params.get("ts_code") for api, params in q.calls if api == "daily_basic")  # no all-market scan


def test_similar_does_not_present_static_native_name_as_historical_observation():
    q = Queries(index_member_all=[{"ts_code": "002371.SZ", "l3_name": "半导体", "in_date": "20200101"}],
                daily_basic=[{"trade_date": "20260924", "close": 1}])
    result = collect_context_dimension("similar_stocks", q, "002371.SZ", historical=True)
    assert result["similar_stocks"]
    assert all("name" not in row for row in result["similar_stocks"])
    assert all(row["similarity"] == "85%" for row in result["similar_stocks"])
    assert "defaults to 85" in result["similar_stocks"][0]["similarity_basis"]


def test_event_signals_are_exact_native_keywords_caps_and_require_observed_disclosures():
    assert native_event_signals([]) == {}
    notices = [{"date": "2026-09-24", "title": f"合同{i}"} for i in range(25)]
    notices[2]["title"] = "投资风险公告"
    notices[23]["title"] = "退市立案公告"
    result = native_event_signals(notices)
    assert len(result["catalyst"]) == 5
    assert all(row["impact"] == "medium" for row in result["catalyst"])
    assert result["warnings"] == ["投资风险公告"]  # no items beyond first20


def test_policy_requires_native_trusted_domain_and_nonempty_real_body():
    row = {"title": "政策", "body": "支持 鼓励 补贴", "url": "https://www.gov.cn/policy"}
    assert native_policy_signals({"policy_dir": [row]}, "半导体", Queries.target) == {"policy_dir": "积极"}
    assert native_policy_signals({"policy_dir": [{**row, "body": ""}]}, "半导体", Queries.target) == {}
    assert native_policy_signals({"policy_dir": [{**row, "url": "https://gov.cn.attacker.example/policy"}]}, "半导体", Queries.target) == {}
    assert trusted_snippet({"url": "https://www.pbc.gov.cn/document"}, "3_macro")


def test_macro_does_not_emit_native_default_neutral_for_empty_or_wrong_domain_evidence():
    row = {"title": "货币政策", "body": "降息 宽松 利好", "url": "https://www.pbc.gov.cn/policy"}
    result = native_macro_signals({"rate_cycle": [row]}, "半导体", Queries.target)
    assert result == {"rate_cycle": "利好（2026 货币政策）"}
    assert native_macro_signals({}, "半导体", Queries.target) == {}
    assert native_macro_signals({"fx_trend": [{**row, "url": "https://untrusted.example"}]}, "半导体", Queries.target) == {}


@pytest.mark.parametrize("body, expected", [
    ("PMI需求回暖、稳定，货币政策宽松利好。", "利好"),
    ("社融需求下行、衰退，货币政策加息紧缩。", "利空"),
    ("M2及需求读数保持不变。", "中性"),
    ("PMI稳定。", "中性"),  # native needs a difference greater than one
    ("PMI利好回暖，但需求下行衰退。", "中性"),
])
def test_growth_uses_exact_native_keyword_rule(body, expected):
    row = {"title": "需求材料", "body": body, "url": "https://www.stats.gov.cn/test"}
    assert native_macro_signals({"growth_momentum": [row]}, "半导体", Queries.target) == {"growth_momentum": expected}


def test_growth_requires_real_body_and_obeys_native_summary_limits():
    row = {"title": "需求材料", "body": "PMI读数说明。", "url": "https://www.stats.gov.cn/test"}
    data = lambda rows: native_macro_signals({"growth_momentum": rows}, "半导体", Queries.target)
    assert data([]) == {}
    assert data([{**row, "body": ""}, {**row, "error": "timeout"}]) == {}
    assert data([{**row, "url": "https://stats.gov.cn.attacker.example/test"}]) == {}
    assert data([{**row, "body": "读数" * 100 + "降息 宽松 利好"}]) == {"growth_momentum": "中性"}
    assert data([row, row, row, {**row, "body": "降息 宽松 利好"}]) == {"growth_momentum": "中性"}


def test_growth_collects_dated_relevant_text_and_retains_derived_provenance():
    q = Queries(npr=[
        {"pubtime": "2026-09-20", "title": "PMI与需求", "url": "https://www.stats.gov.cn/test",
         "content_html": "<p>PMI需求回暖、稳定、利好。</p>"},
        {"pubtime": "2026-09-25", "title": "未来社融", "url": "https://www.gov.cn/future",
         "content_html": "需求下行衰退利空。"},
        {"pubtime": "2026-09-20", "title": "只有标题的M2报告", "url": "https://www.pbc.gov.cn/no-body"},
        {"pubtime": "2026-09-20", "title": "无关材料", "url": "https://www.gov.cn/other",
         "content_html": "办公地址说明。"},
    ])
    data = collect_macro_evidence(q)
    assert data["growth_momentum"] == "利好"
    assert len(data["web_search_snippets"]["growth_momentum"]) == 1
    lineage = data["_field_provenance"]["growth_momentum"]
    assert lineage["origin"] == "derived" and lineage["hypothesis"] is True
    assert lineage["host_extension"] == "macro-growth-keywords-v1"
    assert "_sentiment" in lineage["method"]


def test_macro_endpoint_document_publication_and_body_are_required():
    q = Queries(monetary_policy=[
        {"pub_date": "20260801", "title": "央行货币政策执行报告", "url": "https://www.pbc.gov.cn/report", "content_html": "<p>降息 宽松 利好</p>"},
        {"pub_date": "20260925", "title": "未来报告", "url": "https://www.pbc.gov.cn/future", "content_html": "加息 紧缩 利空"},
        {"pub_date": "20260802", "title": "只提供PDF", "pdf_url": "https://www.pbc.gov.cn/a.pdf"},
    ])
    data = collect_macro_evidence(q)
    assert data["rate_cycle"] == "利好（2026 货币政策）"
    assert len(data["web_search_snippets"]["rate_cycle"]) == 1
    assert "fx_trend" not in data
    assert data["_field_provenance"]["rate_cycle"]["hypothesis"] is True


def test_events_use_dated_notice_titles_and_policy_uses_trusted_body():
    q = Queries(anns_d=[{"ts_code": "002371.SZ", "ann_date": "20260920", "title": "重大合同暨风险提示"},
                       {"ts_code": "002371.SZ", "ann_date": "20260925", "title": "未来立案"}])
    data = collect_text_dimension("15_events", q, "002371.SZ", historical=True)
    assert len(data["catalyst"]) == 1
    assert data["warnings"] == ["重大合同暨风险提示"]
    assert "not proof" in data["_field_provenance"]["warnings"]["absence_scope"]
    q = Queries(npr=[{"pubtime": "2026-09-20", "title": "半导体支持政策", "content_html": "半导体 支持 鼓励 补贴", "url": "https://gov.cn/policy"}])
    data = collect_text_dimension("13_policy", q, "002371.SZ", {"0_basic": {"industry": "半导体"}}, True)
    assert data["policy_dir"] == "积极"
    assert data["subsidy"] == "积极"
    assert "monitoring" not in data


def test_historical_macro_resolves_industry_from_same_source_visible_membership_when_archive_has_no_dependencies():
    q = Queries(index_member_all=[
        {"ts_code": "002371.SZ", "l3_name": "半导体设备", "in_date": "20200101"},
        {"ts_code": "002371.SZ", "l3_name": "未来行业", "in_date": "20260925"},
        {"ts_code": "002371.SZ", "l3_name": "已退出行业", "in_date": "20100101", "out_date": "20200101"},
    ], npr=[{"pubtime": "2026-09-20", "title": "半导体设备宏观政策", "url": "https://gov.cn/policy",
             "content_html": "<p>半导体设备宏观政策：利好 回暖 稳定</p>"}])
    result = collect_context_dimension("3_macro", q, "002371.SZ", historical=True)
    assert result["industry_macro_impact"] == "利好"
    assert "未来行业" not in repr(result)
    assert "已退出行业" not in repr(result)
    assert "stock_basic" not in [api for api, _ in q.calls]
    assert {params["is_new"] for api, params in q.calls if api == "index_member_all"} == {"Y", "N"}
