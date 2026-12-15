from __future__ import annotations

import unittest
from datetime import date

from research_system.adapters.vendors.tushare_text_adapter import (
    collect_text_dimension,
    fetch_bounded_rows,
)


class Queries:
    def __init__(self, responses=None):
        self.target = date(2026, 9, 24)
        self.responses = responses or {}
        self.calls, self.errors = [], []

    def rows(self, api, **params):
        self.calls.append((api, params))
        value = self.responses.get(api, [])
        if isinstance(value, Exception):
            self.errors.append({"api": api, "error_type": type(value).__name__})
            return []
        return value(params) if callable(value) else value


class TushareTextAdapterTests(unittest.TestCase):
    dependencies = {"0_basic": {"data": {"name": "北方华创", "industry": "半导体设备"}}}

    def test_policy_matches_industry_and_keeps_text_without_direction_claim(self):
        q = Queries({"npr": [
            {"pubtime": "2026-09-01 10:00:00", "title": "半导体设备税收支持政策", "content_html": "<p>半导体设备企业税收措施</p>", "pcode": "文1", "puborg": "测试机构", "url": "https://gov.example/doc"},
            {"pubtime": "2026-10-01 10:00:00", "title": "半导体设备未来政策"},
            {"pubtime": "2026-09-01 10:00:00", "title": "农业政策"},
            {"title": "半导体设备未注明发布日期"},
        ]})
        data = collect_text_dimension("13_policy", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(len(data["policy_documents"]), 1)
        self.assertEqual(data["snippets"]["subsidy"][0]["url"], "https://gov.example/doc")
        self.assertNotIn("policy_dir", data)
        self.assertNotIn("subsidy", data)
        self.assertNotIn("积极", repr(data))
        self.assertIn("content_html", q.calls[0][1]["fields"])

    def test_policy_does_not_assign_unrelated_national_documents_to_unknown_industry(self):
        q = Queries({"npr": [{"pubtime": "2026-09-01 10:00:00", "title": "国家政策"}]})
        self.assertEqual(collect_text_dimension("13_policy", q, "002371.SZ"), {})
        self.assertEqual(q.errors[0]["error_type"], "IndustryContextMissing")

    def test_policy_uses_native_365_day_window_and_excludes_older_documents(self):
        q = Queries({"npr": [
            {"pubtime": "2025-12-01 10:00:00", "title": "半导体设备年度政策"},
            {"pubtime": "2025-09-25 00:00:00", "title": "半导体设备窗口首日政策"},
            {"pubtime": "2025-09-24 23:59:59", "title": "半导体设备过期政策"},
        ]})
        data = collect_text_dimension("13_policy", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(len(data["policy_documents"]), 2)
        self.assertEqual(q.calls[0][1]["start_date"], "2025-09-25 00:00:00")
        self.assertEqual(q.calls[0][1]["end_date"], "2026-09-24 23:59:59")

    def test_events_filter_other_stock_future_publication_and_unrelated_news(self):
        q = Queries({"anns_d": [
            {"ts_code": "002371.SZ", "ann_date": "20260923", "rec_time": "2026-09-23 18:30:00", "name": "北方华创", "title": "合同公告", "url": "https://notice.example/1.pdf"},
            {"ts_code": "002371.SZ", "ann_date": "20260923", "rec_time": "2026-09-25 00:00:00", "title": "未来发布"},
            {"ts_code": "600519.SH", "ann_date": "20260923", "title": "别家公司"},
        ], "news": [
            {"datetime": "2026-09-24 09:00:00", "title": "北方华创新产品", "content": "新闻正文"},
            {"datetime": "2026-09-24 09:00:00", "title": "大盘新闻", "content": "无关公司"},
            {"datetime": "2026-09-25 09:00:00", "title": "北方华创未来新闻"},
            {"datetime": "2026-08-01 09:00:00", "title": "北方华创过期新闻"},
        ]})
        data = collect_text_dimension("15_events", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(data["disclosures_count"], 1)
        self.assertEqual(data["news_count"], 1)
        self.assertEqual(len(data["event_timeline"]), 2)
        self.assertEqual(data["catalyst"][0]["event"], "合同公告")
        self.assertEqual(data["warnings"], [])
        self.assertTrue(data["_field_provenance"]["catalyst"]["hypothesis"])
        self.assertEqual(q.calls[1][1]["src"], "cls")

    def test_failed_or_empty_interfaces_never_create_empty_proof_or_polarity(self):
        for responses in ({}, {name: PermissionError("test-only-not-authorized") for name in ("npr", "anns_d", "news", "irm_qa_sz", "dc_hot")}):
            for dimension in ("13_policy", "15_events", "17_sentiment"):
                with self.subTest(dimension=dimension, failed=bool(responses)):
                    q = Queries(responses)
                    data = collect_text_dimension(dimension, q, "002371.SZ", self.dependencies, True)
                    self.assertEqual(data, {})
                    self.assertNotIn("test-only-not-authorized", repr(q.errors))

    def test_sentiment_keeps_dated_answer_and_rank_without_inventing_xueqiu_heat(self):
        q = Queries({"irm_qa_sz": [
            {"ts_code": "002371", "trade_date": "20260920", "pub_time": "2026-09-23 15:00:00", "q": "产品进展？", "a": "公司回复"},
            {"ts_code": "002371", "trade_date": "20260920", "pub_time": "2026-09-25 15:00:00", "q": "未来回答", "a": "未来回复"},
            {"ts_code": "002371", "trade_date": "20260920", "q": "无回复日期", "a": "不能用于历史"},
        ], "dc_hot": [
            {"ts_code": "002371.SZ", "trade_date": "20260924", "rank_time": "2026-09-24 15:00:00", "rank": 20},
            {"ts_code": "600519.SH", "trade_date": "20260924", "rank": 1},
            {"ts_code": "002371.SZ", "trade_date": "20260924", "rank_time": "2026-09-25 15:00:00", "rank": 1},
        ], "news": [{"datetime": "2026-09-24 10:00:00", "title": "北方华创新闻", "content": "原文"}]})
        data = collect_text_dimension("17_sentiment", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(len(data["exchange_qa_snippets"]["irm_qa_sz"]), 1)
        self.assertEqual(data["stock_popularity_count"], 1)
        self.assertEqual(data["news_total_hits"], 1)
        for field in ("thermometer_value", "xueqiu_heat", "guba_volume", "positive_pct", "sentiment_data_available", "sentiment_label", "platform_snippets", "hot_trend_mentions", "hot_trend_hit_count"):
            self.assertNotIn(field, data)
        from research_system.market_data.native_field_contracts import native_field_quality
        self.assertEqual(len(native_field_quality("17_sentiment", data)["missing_optional"]), 6)

    def test_saturated_windows_split_with_fixed_query_bound_and_partial_marker(self):
        q = Queries({"npr": [{"pubtime": "2026-09-24", "title": "半导体设备政策"}] * 500})
        rows = fetch_bounded_rows(q, "npr", days=365, cap=500, timed=True)
        self.assertEqual(len(q.calls), 4)
        self.assertEqual(len(rows), 1)
        self.assertTrue(any(error["error_type"] == "ResponseTruncated" for error in q.errors))
        self.assertNotEqual(q.calls[0][1]["start_date"], q.calls[1][1]["start_date"])

    def test_announcement_success_survives_news_permission_failure(self):
        q = Queries({"anns_d": [{"ts_code": "002371.SZ", "ann_date": "20260924", "title": "真实公告"}], "news": PermissionError("test-only")})
        data = collect_text_dimension("15_events", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(data["recent_notices"][0]["title"], "真实公告")
        self.assertNotIn("recent_news", data)
        self.assertEqual(q.errors, [{"api": "news", "error_type": "PermissionError"}])


if __name__ == "__main__":
    unittest.main()
