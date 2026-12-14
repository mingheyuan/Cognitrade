"""Batch 3 tests: 17_sentiment standardized A-share口径, unified_web_search, and 19_contests field alignment."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors import unified_web_search as uws
from research_system.adapters.vendors.uzi_contest_adapter import UziContestAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.market_data.native_field_contracts import native_field_quality


# ---------------------------------------------------------------------------
# 1. 17_sentiment standardized backtestable A-share sentiment
# ---------------------------------------------------------------------------

def _fake_settings():
    return SimpleNamespace(
        tushare_proxy_token="proxy-test",
        tushare_token="",
        tushare_proxy_url="https://example.invalid",
        tushare_request_timeout_seconds=5,
        workspace_root="/tmp",
    )


def test_sentiment_standardized_ashare_full_fields_and_strict_pit(monkeypatch):
    target = date(2026, 9, 24)
    cutoff = datetime(2026, 9, 24, 23, 59, 59, tzinfo=timezone.utc)

    qa_rows = [
        # Valid PIT Q&A with positive polarity words
        {
            "ts_code": "002371.SZ",
            "name": "北方华创",
            "trade_date": "20260920",
            "pub_time": "2026-09-21 16:30:00",
            "q": "公司半导体设备订单和景气度如何？",
            "a": "公司订单稳步增长，产品处于行业领先优势地位，量产推进积极。",
        },
        # Future answer after target -> MUST BE EXCLUDED
        {
            "ts_code": "002371.SZ",
            "name": "北方华创",
            "trade_date": "20260924",
            "pub_time": "2026-09-26 10:00:00",
            "q": "未来问答",
            "a": "严重亏损下滑恶化处罚退市",
        },
    ]
    dc_rows = [
        {"ts_code": "002371.SZ", "trade_date": "20260922", "rank": 28, "pct_change": 3.5, "current_price": 320.0},
        {"ts_code": "002371.SZ", "trade_date": "20260910", "rank": 55, "pct_change": 1.2, "current_price": 305.0},
        # Future hot rank -> MUST BE EXCLUDED
        {"ts_code": "002371.SZ", "trade_date": "20260929", "rank": 1, "pct_change": 9.9, "current_price": 400.0},
    ]
    ths_rows = [
        {
            "ts_code": "002371.SZ",
            "trade_date": "20260923",
            "rank": 19,
            "pct_change": 4.1,
            "current_price": 330.0,
            "concept": '["半导体概念", "芯片概念", "国产替代"]',
        },
        # Future THS rank -> MUST BE EXCLUDED
        {
            "ts_code": "002371.SZ",
            "trade_date": "20261008",
            "rank": 2,
            "pct_change": 8.0,
            "current_price": 390.0,
            "concept": '["未来概念"]',
        },
    ]

    class FakeClient:
        def query(self, api, **params):
            if api == "irm_qa_sz":
                return pd.DataFrame(qa_rows)
            if api == "dc_hot":
                return pd.DataFrame(dc_rows)
            if api == "ths_hot":
                return pd.DataFrame(ths_rows)
            return pd.DataFrame([])

    monkeypatch.setattr(router, "create_tushare_client", lambda *_a, **_k: FakeClient())
    trace = []
    res = router.collect_preferred_dimension(
        "17_sentiment",
        "002371.SZ",
        settings=_fake_settings(),
        as_of_date=target,
        dependencies={"0_basic": {"data": {"name": "北方华创"}}, "_tushare_cutoff_at": cutoff},
        trace=trace,
    )
    assert res is not None
    data = res["data"]
    quality = native_field_quality("17_sentiment", {"raw": data})
    assert quality["quality"] == "full"
    assert quality["data_gaps"] == []

    # Verify PIT exclusion
    assert "未来概念" not in data["hot_trend_mentions"]["concepts"]
    assert "半导体概念" in data["hot_trend_mentions"]["concepts"]
    assert data["hot_trend_mentions"]["eastmoney_top100_days_30d"] == 2
    assert data["hot_trend_mentions"]["ths_top100_days_30d"] == 1
    assert data["hot_trend_mentions"]["best_rank_30d"] == 19
    assert data["positive_pct"] == "100.0%"
    assert "乐观" in data["sentiment_label"]
    assert isinstance(data["thermometer_value"], int) and 0 <= data["thermometer_value"] <= 100
    assert "A股标准热度" in data["xueqiu_heat"]
    assert "irm_qa_sz" in data["platform_snippets"]
    assert "hot_rank_30d" in data["platform_snippets"]
    assert data["stock_popularity"]["eastmoney"]  # backward compatibility
    assert data["sentiment_basis"]["policy"] == "tushare-standardized-ashare-sentiment-v1"


def test_sentiment_no_polarity_hits_never_fabricates_50_pct(monkeypatch):
    target = date(2026, 9, 24)

    class FakeClient:
        def query(self, api, **params):
            if api == "dc_hot":
                return pd.DataFrame([{"ts_code": "002371.SZ", "trade_date": "20260920", "rank": 40, "pct_change": 1.0, "current_price": 300.0}])
            return pd.DataFrame([])

    monkeypatch.setattr(router, "create_tushare_client", lambda *_a, **_k: FakeClient())
    res = router.collect_preferred_dimension(
        "17_sentiment",
        "002371.SZ",
        settings=_fake_settings(),
        as_of_date=target,
        trace=[],
    )
    assert res is not None
    assert res["data"].get("positive_pct") in (None, "证据不足")
    assert "无极性词命中" in res["data"]["sentiment_label"]
    assert res["data"]["thermometer_value"] > 0
    quality = native_field_quality("17_sentiment", {"raw": res["data"]})
    assert "positive_pct" in quality["data_gaps"]


def test_native_search_cache_hook_routes_to_compliant_provider(tmp_path, monkeypatch):
    from importlib import import_module
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime
    from research_system.adapters.vendors.uzi_search_cache import install_native_search_cache_identity

    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    Uzi392FetcherRuntime(workspace_root=tmp_path)
    install_native_search_cache_identity()
    module = import_module("lib.web_search")

    seen = {}

    def fake_unified(query, **kwargs):
        seen["query"] = query
        seen["kwargs"] = kwargs
        return {
            "status": "ok",
            "provider": "tavily",
            "from_cache": False,
            "cache_key": "k",
            "results": [{"title": "央行降息", "body": "货币政策宽松", "url": "https://www.pbc.gov.cn/1", "source": "tavily"}],
            "attempts": [],
        }

    monkeypatch.setattr(uws, "unified_search", fake_unified)
    rows = module.search_trusted("2026 中国 利率 after:2025-09-24 before:2026-09-25", dim_key="3_macro", max_results=4)
    assert len(rows) == 1 and rows[0]["source"] == "tavily"
    assert seen["query"] == "2026 中国 利率"
    assert "stats.gov.cn" in seen["kwargs"]["domains"]
    assert seen["kwargs"]["start_date"] == "2025-09-24"
    assert seen["kwargs"]["end_date"] == "2026-09-25"


# ---------------------------------------------------------------------------
# 2. unified_web_search: SHA-256 keys, no-error caching, Tavily/Exa/Serper
# ---------------------------------------------------------------------------

def test_unified_search_sha256_separates_long_shared_prefix(tmp_path, monkeypatch):
    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    prefix = "site:gov.cn OR site:csrc.gov.cn OR site:miit.gov.cn OR site:ndrc.gov.cn OR site:samr.gov.cn OR site:pbc.gov.cn "
    assert len(prefix) > 100
    q1 = prefix + "半导体设备 国家政策"
    q2 = prefix + "银行 反垄断"

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json["query"])
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = lambda: None
        resp.json.return_value = {
            "results": [{"title": f"Hit for {json['query'][-4:]}", "content": "正文摘要", "url": "https://gov.cn/a"}]
        }
        return resp

    monkeypatch.setattr(uws.requests, "post", fake_post)

    r1 = uws.unified_search(q1, cache_dir=tmp_path, allow_ddgs_fallback=False)
    r2 = uws.unified_search(q2, cache_dir=tmp_path, allow_ddgs_fallback=False)
    r1_cached = uws.unified_search(q1, cache_dir=tmp_path, allow_ddgs_fallback=False)

    assert len(calls) == 2
    assert r1["cache_key"] != r2["cache_key"]
    assert r1["results"][0]["title"] != r2["results"][0]["title"]
    assert r1_cached["from_cache"] is True
    assert r1_cached["results"] == r1["results"]


@pytest.mark.parametrize("status_code,expected_status", [(429, "rate_limited"), (202, "blocked")])
def test_unified_search_never_caches_errors_or_empty(tmp_path, monkeypatch, status_code, expected_status):
    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    calls = {"n": 0}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls["n"] += 1
        resp = MagicMock()
        resp.status_code = status_code
        if status_code == 202:
            def _raise():
                err = RuntimeError("HTTP 202 AnomalyDetectionBlock")
                err.response = resp
                raise err
            resp.raise_for_status = _raise
        else:
            resp.raise_for_status = lambda: None
        return resp

    monkeypatch.setattr(uws.requests, "post", fake_post)

    r1 = uws.unified_search("北方华创 政策", cache_dir=tmp_path, allow_ddgs_fallback=False)
    r2 = uws.unified_search("北方华创 政策", cache_dir=tmp_path, allow_ddgs_fallback=False)

    assert r1["status"] == expected_status
    assert r2["status"] == expected_status
    assert calls["n"] == 2  # Never cached failure
    assert list(tmp_path.glob("*.json")) == []


def test_unified_search_exa_and_serper_payloads(monkeypatch):
    uws._MEM_CACHE.clear()
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("EXA_API_KEY", "exa-test-key")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    captured = {}

    def fake_exa_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = lambda: None
        resp.json.return_value = {
            "results": [{"title": "半导体支持政策", "text": "工信部支持半导体设备发展", "url": "https://www.miit.gov.cn/1", "publishedDate": "2026-09-01"}]
        }
        return resp

    monkeypatch.setattr(uws.requests, "post", fake_exa_post)
    r_exa = uws.unified_search(
        "半导体设备 政策",
        domains=("gov.cn", "miit.gov.cn"),
        start_date="2025-09-24",
        end_date="2026-09-24",
        allow_ddgs_fallback=False,
    )
    assert r_exa["status"] == "ok" and r_exa["provider"] == "exa"
    assert captured["url"] == "https://api.exa.ai/search"
    assert captured["json"]["includeDomains"] == ["gov.cn", "miit.gov.cn"]
    assert captured["json"]["startPublishedDate"].startswith("2025-09-24")
    assert captured["headers"]["x-api-key"] == "exa-test-key"

    # Now test Serper
    uws._MEM_CACHE.clear()
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.setenv("SERPER_API_KEY", "serper-test-key")

    def fake_serper_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = lambda: None
        resp.json.return_value = {
            "organic": [{"title": "中证报报道", "snippet": "北方华创订单高景气", "link": "https://www.cs.com.cn/a", "date": "2026-09-20"}]
        }
        return resp

    monkeypatch.setattr(uws.requests, "post", fake_serper_post)
    r_serper = uws.unified_search("北方华创", domains=("cs.com.cn",), end_date="2026-09-24", allow_ddgs_fallback=False)
    assert r_serper["status"] == "ok" and r_serper["provider"] == "serper"
    assert "site:cs.com.cn" in captured["json"]["q"]
    assert "before:2026-09-24" in captured["json"]["q"]


def test_uzi_web_search_adapter_routes_to_compliant_provider(monkeypatch):
    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")

    def fake_post(url, json=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = lambda: None
        resp.json.return_value = {
            "results": [{"title": "央行货币政策报告", "content": "保持流动性合理充裕", "url": "https://www.pbc.gov.cn/report"}]
        }
        return resp

    monkeypatch.setattr(uws.requests, "post", fake_post)
    out = UziWebSearchAdapter().search(query="央行 货币政策", dimension="macro", max_results=5)
    assert out["search_provider"] == "tavily"
    assert out["result_count"] == 1
    assert out["results"][0]["source_id"] == "pbc"
    assert out["source_trace"][0]["transport"] == "tavily"


def test_policy_search_routes_through_unified_search_when_key_present(tmp_path, monkeypatch):
    from research_system.adapters.vendors import uzi_policy_search as policy

    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    seen_calls = []

    def fake_unified(query, **kwargs):
        seen_calls.append((query, kwargs))
        return {
            "status": "ok",
            "provider": "tavily",
            "from_cache": False,
            "cache_key": "k",
            "results": [{"title": "政策通知", "body": "支持、鼓励、给予补贴", "url": "https://www.gov.cn/policy/1"}],
            "attempts": [],
        }

    monkeypatch.setattr(uws, "unified_search", fake_unified)

    class FakePage:
        status_code = 200
        content = b'<meta name="pubdate" content="2026-09-20">'
        def raise_for_status(self): pass
        def iter_content(self, **_): yield self.content
        def close(self): pass

    res = policy.collect_policy_search(
        industry="半导体设备",
        as_of_date=date(2026, 9, 24),
        workspace_root=tmp_path,
        http=SimpleNamespace(get=lambda *a, **k: FakePage()),
    )
    assert len(seen_calls) == 4
    for q_text, kw in seen_calls:
        assert "after:" not in q_text and "before:" not in q_text
        assert kw["start_date"] == "2025-09-24"
        assert kw["end_date"] == "2026-09-25"
    assert all(res["data"][f] == "积极" for f in policy.FIELDS)


# ---------------------------------------------------------------------------
# 3. 19_contests canonical field alignment
# ---------------------------------------------------------------------------

def test_contest_adapter_emits_canonical_and_legacy_keys(monkeypatch):
    settings = SimpleNamespace(
        sensitive_sources_enabled=False,
        sensitive_source_allowlist=[],
        xueqiu_cookie="",
        browser_sources_enabled=False,
    )
    adapter = UziContestAdapter(settings)
    monkeypatch.setattr(adapter, "_taoguba", lambda _s: [{"title": "实盘帖", "url": "https://www.taoguba.com.cn/Article/1/1"}])
    monkeypatch.setattr(adapter, "_ths", lambda _s: [{"nickname": "高手A", "return_pct": 65.2}])
    monkeypatch.setattr(adapter, "_dpswang", lambda: [{"reachable": True, "url": "https://www.dpswang.com/match/list"}])

    snap = adapter.get_snapshot(symbol="002371.SZ")
    assert snap["tgb_mentions"] == snap["taoguba_mentions"]
    assert snap["ths_simu"] == snap["ths_simulator"]
    assert snap["summary"]["tgb_mentions_count"] == 1
    assert snap["summary"]["taoguba_mentions_count"] == 1
    assert snap["summary"]["ths_evidence_count"] == 1
    assert snap["availability"] == "available"
    assert UziContestAdapter._xueqiu_symbol("002371.SZ") == "SZ002371"
    assert UziContestAdapter._xueqiu_symbol("600519.SH") == "SH600519"
    assert UziContestAdapter._xueqiu_symbol("832566.BJ") == "BJ832566"
    assert UziContestAdapter._xueqiu_symbol("0700.HK") == "HK00700"
    assert UziContestAdapter._xueqiu_symbol("AAPL") == "AAPL"


def test_events_recent_news_enrichment_respects_pit_and_prefers_exa(monkeypatch):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import _complete_events_recent_news

    uws._MEM_CACHE.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    seen = {}

    def fake_unified(query, **kwargs):
        seen["query"] = query
        seen["kwargs"] = kwargs
        return {
            "status": "ok",
            "provider": "exa",
            "from_cache": False,
            "cache_key": "k",
            "results": [
                {"title": "合规历史新闻", "body": "内容", "url": "https://www.cs.com.cn/1", "published_at": "2026-09-20T00:00:00Z"},
                {"title": "未来新闻应过滤", "body": "内容", "url": "https://www.cs.com.cn/2", "published_at": "2026-09-26T00:00:00Z"},
                {"title": "无日期历史应过滤", "body": "内容", "url": "https://www.cs.com.cn/3", "published_at": None},
            ],
            "attempts": [],
        }

    monkeypatch.setattr(uws, "unified_search", fake_unified)
    base = {"data": {"recent_notices": [], "disclosures_count": 10}, "field_sources": {}, "_source_trace": []}
    out = _complete_events_recent_news(
        base, "002371.SZ",
        as_of_date=date(2026, 9, 24),
        dependencies={"0_basic": {"data": {"name": "北方华创"}}},
    )
    assert seen["kwargs"]["prefer_provider"] == "exa"
    assert len(out["data"]["recent_news"]) == 1
    assert out["data"]["recent_news"][0]["title"] == "合规历史新闻"


def test_trap_verified_clean_empty_signals_allowed():
    payload = {
        "raw": {
            "risk_score": 0,
            "trap_likelihood": "低风险（量价、财报与社媒检索均未见明显杀猪盘信号）",
            "pump_dump_signals": [],
            "warning_flags": [],
            "trap_coverage": {
                "policy": "trap-quant-and-search-guard-v1",
                "complete_assessment": True,
                "quant_signals_hit": 0,
                "social_signals_hit": 0,
            },
        }
    }
    q = native_field_quality("18_trap", payload)
    assert q["quality"] == "full"
    assert q["data_gaps"] == []
    assert set(q["allowed_empty_fields"]) == {"pump_dump_signals", "warning_flags"}

