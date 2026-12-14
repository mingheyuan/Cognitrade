"""Announcement discovery, PIT receipts, and DDGS-first per-field fallback."""
from datetime import date, datetime
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from research_system.adapters.vendors.cninfo_notice_adapter import CninfoNoticeAdapter
from research_system.adapters.vendors import uzi_industry_evidence as evidence

TARGET = date(2026, 9, 24)
URL = "https://static.cninfo.com.cn/finalpage/2026-08-10/1225465126.PDF"
TEXT = "2026年国内半导体设备国产化率预计提升至29%。"


def _row(identifier="1225465126", published="2026-08-10", body=TEXT):
    return {"announcementId": identifier, "announcementTime": int(datetime.fromisoformat(published).replace(
        tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()*1000),
        "announcementTitle": "其他发行人：上市公告书", "secCode": "301717", "secName": "其他发行人",
        "adjunctUrl": f"finalpage/{published}/{identifier}.PDF", "announcementContent": body}


def _response(payload):
    return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: payload)


def _catalog(**kwargs):
    return {"results": [{"url": URL, "body": TEXT, "published_at": "2026-08-10",
                         "provider_id": "cninfo_announcement_fulltext", "announcement_id": "1225465126",
                         "issuer": "其他发行人", "catalog_receipt_sha256": "receipt"}], "source_trace": []}


def test_fulltext_search_finds_body_without_industry_in_issuer_title():
    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return _response({"announcements": [_row(body="2026年国内半导体设备<em>国产化率</em>预计提升至29%。")],
                          "totalAnnouncement": 1})
    payload = CninfoNoticeAdapter().search_public_documents(query="国产化率", start_date=date(2025, 9, 24),
        end_date=TARGET, deadline=monotonic()+5, get=get)
    row = payload["results"][0]
    assert row["body"] == TEXT and row["url"] == URL
    assert row["announcement_id"] == "1225465126" and len(row["catalog_receipt_sha256"]) == 64
    assert calls[0][1]["params"]["isfulltext"] == "true"
    assert calls[0][1]["allow_redirects"] is False


def test_listing_enforces_publication_attachment_identity_and_dates():
    inconsistent = _row(); inconsistent["announcementId"] = "999"
    external = _row(); external["adjunctUrl"] = "https://untrusted.example/report.PDF"
    mismatch = _row(); mismatch["adjunctUrl"] = "finalpage/2026-08-11/1225465126.PDF"
    rows = [_row(), _row(published="2026-09-25"), _row(published="2024-08-10"), inconsistent, external, mismatch]
    payload = CninfoNoticeAdapter().search_public_documents(query="国产化率", start_date=date(2025, 9, 24),
        end_date=TARGET, deadline=monotonic()+5, get=lambda *_a, **_k: _response({"announcements": rows}))
    assert len(payload["results"]) == 1
    assert payload["source_trace"][0]["rejected_count"] == 5


def test_catalog_pagination_is_bounded_and_coverage_is_not_claimed_complete():
    calls = []
    def get(*_a, **kwargs):
        page = kwargs["params"]["pageNum"]; calls.append(page)
        return _response({"announcements": [_row(str(100+page))], "totalAnnouncement": 100})
    payload = CninfoNoticeAdapter().search_public_documents(query="国产化率", start_date=date(2025, 9, 24),
        end_date=TARGET, deadline=monotonic()+5, page_size=1, max_pages=2, get=get)
    assert calls == [1, 2] and len(payload["results"]) == 2
    assert payload["source_trace"][-1]["truncated"] is True
    assert CninfoNoticeAdapter().search_public_documents(query="x", start_date=TARGET, end_date=TARGET,
        deadline=monotonic()-1, get=lambda *_a, **_k: pytest.fail("exhausted deadline"))["source_trace"][0]["status"] == "timeout"


@pytest.mark.parametrize("payload", [{"error": "secret"}, {"announcements": None}])
def test_malformed_catalog_cannot_be_confused_with_successful_empty_response(payload):
    result = CninfoNoticeAdapter().search_public_documents(query="国产化率", start_date=TARGET, end_date=TARGET,
        deadline=monotonic()+5, get=lambda *_a, **_k: _response(payload))
    assert result["results"] == [] and result["source_trace"][0]["status"] == "provider_unavailable"
    assert "secret" not in repr(result)


def test_ddgs_hits_all_fields_skips_cninfo_entirely():
    text = TEXT + "2026年全球半导体设备行业销售额1659亿美元，同比增长23.2%。"
    values, _, _ = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=lambda **_k: {"results": [{"url": URL, "body": text}]},
        read=lambda *_a, **_k: pytest.fail("dated complete snippet needs no read"),
        notice_search=lambda *_a, **_k: pytest.fail("DDGS already supplied every field"))
    assert set(values) == set(evidence.FIELDS)


def test_cninfo_only_fills_missing_fields_and_keeps_ddgs_priority():
    order, calls = [], []
    text = "2026年全球半导体设备行业销售额1659亿美元，同比增长23.2%。"
    def search(**kwargs):
        order.append("ddgs")
        return {"results": [{"url": URL, "body": text}]}
    def notice_search(*_a, **kwargs):
        order.append("cninfo"); calls.append(kwargs["fields"])
        payload = _catalog()
        payload["results"][0]["body"] += "2026年全球半导体设备行业销售额999亿美元，同比增长99%。"
        return payload
    values, materials, _ = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=search, read=lambda row, **_k: row["body"], notice_search=notice_search)
    assert order == ["ddgs"]*3 + ["cninfo"] and calls == [["penetration"]]
    assert values["growth"]["value"] == "23.2%" and values["tam"]["value"] == "1659 亿美元"
    assert values["penetration"]["provider_id"] == "cninfo_announcement_fulltext"
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备"}}, as_of_date=TARGET,
        collect=lambda *_a, **_k: (values, materials, []))
    assert result["field_sources"]["penetration"]["catalog_receipt_sha256"] == "receipt"


def test_ddgs_error_still_attempts_cninfo_before_estimates():
    def search(**_k):
        raise ConnectionError("secret")
    values, materials, trace = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=search, read=lambda row, **_k: row["body"], notice_search=lambda *_a, **_k: _catalog())
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备"}}, as_of_date=TARGET,
        collect=lambda *_a, **_k: (values, materials, trace))
    assert result["data"]["penetration"].startswith("国产化率 29%")
    assert result["data"]["industry_field_status"]["growth"]["status"] == "estimated"
    assert "secret" not in repr(result)


def test_both_sources_failing_reach_marked_estimates_for_each_field():
    calls = []
    def search(**_k):
        raise ConnectionError("secret")
    def notice_search(*_a, **_k):
        calls.append("cninfo")
        raise ConnectionError("secret")
    values, materials, trace = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=search, notice_search=notice_search)
    result = evidence.complete_industry_result({"data": {"industry": "半导体设备"}}, as_of_date=TARGET,
        collect=lambda *_a, **_k: (values, materials, trace))
    assert calls == ["cninfo"] and values == {}
    assert all(result["data"]["industry_field_status"][field]["status"] == "estimated" for field in evidence.FIELDS)
    assert all(result["data"]["industry_field_status"][field]["reason"] == "material_acquisition_failed" for field in evidence.FIELDS)
    assert all("原生估计，无日期证据" in result["data"][field] for field in evidence.FIELDS)
    assert "secret" not in repr(result)


@pytest.mark.parametrize("text, expected, status", [
    ("从半导体设备整体来看，根据华泰证券研究所数据，2025年国内半导体设备国产化率预计为23%，2026年预计进一步提升至29%。", "国产化率 29%", "forecast"),
    ("国内半导体设备国产化率从2024年的约16%提升至2026年的30%以上，刻蚀、清洗等核心环节国产化率已突破40%-50%。", "国产化率 ≥30%", "reported"),
])
def test_multi_year_rate_chooses_target_period_and_keeps_forecasts_and_bounds(text, expected, status):
    found = evidence.extract_values(text, "半导体设备", target=TARGET)["penetration"]
    assert found["value"] == expected and found["metric_period"] == 2026
    assert found["metric_status"] == status


def test_observed_comparison_keeps_current_statement_year_for_latest_value():
    text = "根据报告，2025年中国大陆半导体设备国产化率从2024年的16%跃升至21%。"
    found = evidence.extract_values(text, "半导体设备", target=TARGET)["penetration"]
    assert found["value"] == "国产化率 21%" and found["metric_period"] == 2025
    forecast = evidence.extract_values("预计2026年国内半导体设备国产化率达到29%。", "半导体设备", target=TARGET)
    assert forecast["penetration"]["metric_status"] == "forecast"


def test_kept_catalog_value_is_not_relabelled_as_pdf_text():
    values, _, _ = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=lambda **_k: {"results": []}, notice_search=lambda *_a, **_k: _catalog(),
        read=lambda *_a, **_k: "2025年国内半导体设备国产化率21%。")
    assert values["penetration"]["metric_period"] == 2026
    assert values["penetration"]["material_scope"] == "catalog_excerpt"


def test_thousands_separator_and_yoy_base_do_not_corrupt_market_size_or_period():
    text = "根据SEMI数据，2026年全球半导体制造设备销售额预计将达到1,659亿美元，较2025年同比增长23.2%。"
    found = evidence.extract_values(text, "半导体设备", target=TARGET)
    assert found["tam"]["value"] == "1659 亿美元"
    assert found["growth"]["value"] == "23.2%" and found["growth"]["metric_period"] == 2026


def test_catalog_ranks_metric_period_before_disclosure_recency():
    payload = _catalog()
    payload["results"].insert(0, {"url": "https://static.cninfo.com.cn/finalpage/2026-08-20/1225481586.PDF",
        "published_at": "2026-08-20", "body": "2024年国内半导体设备国产化率16%。"})
    values, _, _ = evidence.collect_materials("半导体设备", TARGET, deadline=monotonic()+5,
        search=lambda **_k: {"results": []}, notice_search=lambda *_a, **_k: payload,
        read=lambda row, **_k: row["body"])
    assert values["penetration"]["metric_period"] == 2026


@pytest.mark.parametrize("text", [
    "2026年半导体设备特殊涂层零部件国产化率12.4%。",
    "2026年半导体设备国产化率约29%-35%。",
    "2026年半导体设备行业中刻蚀设备国产化率达到50%。",
])
def test_segment_and_range_cannot_become_an_exact_overall_industry_rate(text):
    assert "penetration" not in evidence.extract_values(text, "半导体设备", target=TARGET)


def test_pdf_page_break_does_not_drop_a_multi_year_value(monkeypatch):
    import pypdf
    import requests
    pages = [SimpleNamespace(extract_text=lambda: "") for _ in range(5)]
    pages += [SimpleNamespace(extract_text=lambda: "6\n从半导体 设备整体来看，2025年国内半导体设备国产化率预计"),
              SimpleNamespace(extract_text=lambda: "7\n为23%，2026年预计进一步提升至29%。")]
    monkeypatch.setattr(pypdf, "PdfReader", lambda *_a, **_k: SimpleNamespace(pages=pages))
    class Response:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *_a): pass
        def raise_for_status(self): pass
        def iter_content(self, *_a): return [b"%PDF-example"]
    monkeypatch.setattr(requests, "get", lambda *_a, **_k: Response())
    row = {"url": URL}
    text = evidence._read_material(row, deadline=monotonic()+5)
    assert "预计 为" not in text and "7 为" not in text
    assert evidence.extract_values(text, "半导体设备", target=TARGET)["penetration"]["value"] == "国产化率 29%"
    assert row["document_pages_read"] == 7 and row["document_text_truncated"] is False


@pytest.mark.parametrize("target", [None, TARGET])
def test_normal_and_historical_routing_use_the_same_live_source_chain(monkeypatch, target):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
    from research_system.adapters.vendors import tushare_dimension_router as router
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: {
        "data": {"industry": "半导体设备"}, "source": "tushare_proxy", "_pipeline": {"quality": "full"}})
    monkeypatch.setattr(evidence.UziWebSearchAdapter, "search", lambda *_a, **_k: {"results": []})
    monkeypatch.setattr(evidence, "_search_announcements", lambda *_a, **_k: _catalog())
    monkeypatch.setattr(evidence, "_read_material", lambda row, **_k: row["body"])
    result = source_priority.run_preferred_dimension("7_industry", "002371.SZ", lambda: pytest.fail("unexpected native"),
        as_of_date=target, settings=SimpleNamespace())
    assert result["data"]["penetration"].startswith("国产化率 29%")
    assert result["field_sources"]["penetration"]["provider"] == "cninfo_announcement_fulltext"


def test_topic_catalog_discovers_issuer_without_manual_url_or_company(monkeypatch):
    calls = []
    def search(self, **kwargs):
        calls.append(kwargs["query"])
        return _catalog()
    monkeypatch.setattr(CninfoNoticeAdapter, "search_public_documents", search)
    payload = evidence._search_announcements("半导体设备", TARGET, fields=["penetration"], deadline=monotonic()+5)
    assert calls == ["国产化率"] and payload["results"][0]["url"] == URL
