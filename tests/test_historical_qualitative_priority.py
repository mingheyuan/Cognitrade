"""Historical independent skills execute the same source order as native UZI."""
from datetime import date, datetime, timezone
from importlib import import_module
from types import SimpleNamespace

import pandas as pd
import pytest

from research_system.adapters.vendors import tushare_dimension_router as router

DAY = date(2026, 9, 24)
CUTOFF = datetime(2026, 9, 24, 15, 59, 59, tzinfo=timezone.utc)
SPECS = [
    ("policy", "PolicySnapshotSkill", "policy_signals", "snippets.policy_dir"),
    ("events", "EventsSnapshotSkill", "event_notices", "recent_notices"),
    ("sentiment", "SentimentSnapshotSkill", "news_samples", "exchange_qa_snippets.irm_qa_sz"),
]


def registry(*, configured=True):
    return SimpleNamespace(
        settings=SimpleNamespace(
            tushare_proxy_token="proxy-test" if configured else "",
            tushare_token="official-test" if configured else "",
            tushare_proxy_url="https://example.invalid", tushare_request_timeout_seconds=2,
            workspace_root="/unused",
        ),
        get_provider_chain=lambda *_args: [],
    )


def context():
    return {"0_basic": {"data": {"name": "北方华创", "industry": "半导体设备"},
                          "_pit_context": {"safe": True, "requested_as_of_date": DAY.isoformat()}}}


def responses(kind, source):
    if kind == "policy":
        return {"npr": [{"pubtime": "2026-09-23 10:00:00", "title": "半导体设备政策" if source == "tushare_proxy" else "半导体设备反垄断监管政策", "url": "https://gov.example/doc"}]}
    if kind == "events":
        return ({"anns_d": [{"ts_code": "002371.SZ", "ann_date": "20260923", "rec_time": "2026-09-23 18:00:00", "title": "真实公告", "url": "https://notice.example/doc"}]}
                if source == "tushare_proxy" else
                {"news": [{"datetime": "2026-09-24 10:00:00", "title": "002371 新产品新闻", "content": "已发布原文"}]})
    return ({"irm_qa_sz": [{"ts_code": "002371.SZ", "trade_date": "20260923", "pub_time": "2026-09-23 15:00:00", "q": "产品进展", "a": "公开回复"}]}
            if source == "tushare_proxy" else
            {"dc_hot": [{"ts_code": "002371.SZ", "trade_date": "20260924", "rank_time": "15:00:00", "rank": 20}]})


def fake_clients(monkeypatch, order, response_for):
    class Client:
        def __init__(self, source):
            self.source = source

        def query(self, api, **params):
            order.append(self.source)
            response = response_for(self.source, api, params)
            if isinstance(response, Exception):
                raise response
            return pd.DataFrame(response)

    monkeypatch.setattr(router, "create_tushare_client", lambda _token, *, source_id, **_kwargs: Client(source_id))


def skill_with_old_source(monkeypatch, kind, class_name, old_field, order, *, configured=True, verified_empty=False):
    module = import_module(f"domain_packs.finance_ashare.skills.{kind}_snapshot.skill")
    skill = getattr(module, class_name)(provider_registry=registry(configured=configured))

    def old_source(**kwargs):
        assert kwargs["as_of_date"] == DAY
        order.append("old")
        if verified_empty:
            return {"event_notices": [], "event_keywords": [], "observation_status": "verified_empty", "observation_window_days": 180}
        return {old_field: [{"date": "2026-09-20", "title": "旧源证据"}]}

    monkeypatch.setattr(skill.adapter, f"get_{kind}_snapshot", old_source)
    if kind == "policy":
        from research_system.adapters.vendors import uzi_policy_search
        # This suite isolates endpoint ordering; bounded native search behavior
        # and ingestion are exercised in test_policy_search.py.
        monkeypatch.setattr(uzi_policy_search, "collect_policy_search", lambda **_: {
            "data": {"query_window": {"start": "2025-09-24", "end": "2026-09-24"}}})
    # Historical fallback must not silently reintroduce today's search/news.
    def unbounded(*_args, **_kwargs):
        pytest.fail("unbounded current source queried for historical input")
    monkeypatch.setattr(module.UziWebSearchAdapter, "search", unbounded)
    monkeypatch.setattr(module.UziNewsAdapter, "get_news", unbounded)
    if kind == "sentiment":
        monkeypatch.setattr(module.UziHotTrendAdapter, "get_mentions", unbounded)
    return skill


@pytest.mark.parametrize("kind,class_name,old_field,preferred_path", SPECS)
def test_historical_skill_executes_proxy_official_and_old_with_provenance(monkeypatch, kind, class_name, old_field, preferred_path):
    order = []
    fake_clients(monkeypatch, order, lambda source, api, _params: responses(kind, source).get(api, []))
    skill = skill_with_old_source(monkeypatch, kind, class_name, old_field, order)
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY, cutoff_at=CUTOFF, dependencies=context())
    assert list(dict.fromkeys(order)) == ["tushare_proxy", "tushare", "old"]
    assert result["source"]["source_id"] == "tushare_proxy"
    assert result["field_sources"][preferred_path] == f"tushare_proxy_{kind}"
    assert result["field_sources"][old_field] == f"uzi_{kind}_multi"
    assert result["facts"][old_field][0]["title"] == "旧源证据"
    assert result["facts"]["_uzi_raw_result"]["_pipeline"]["quality"] == "partial"
    assert result["degraded"] is True
    assert result["source_trace"][0]["source_id"] == "tushare_proxy"
    assert result["source_trace"][1]["source_id"] == "tushare"
    assert all(row["publication_cutoff"] == DAY.isoformat()
               for trace in result["source_trace"][:2] for row in trace["queries"])
    official_path = {"policy": "snippets.anti_trust", "events": "recent_news", "sentiment": "stock_popularity.eastmoney"}[kind]
    assert result["field_sources"][official_path] == f"tushare_{kind}"


@pytest.mark.parametrize("kind,class_name,old_field,preferred_path", SPECS)
@pytest.mark.parametrize("failed", [False, True])
def test_unavailable_preferred_sources_keep_bounded_fallback_and_actual_attempts(monkeypatch, kind, class_name, old_field, preferred_path, failed):
    order = []
    fake_clients(monkeypatch, order, lambda *_args: PermissionError("must-not-leak-test-secret") if failed else [])
    skill = skill_with_old_source(monkeypatch, kind, class_name, old_field, order)
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY, dependencies=context())
    assert list(dict.fromkeys(order)) == ["tushare_proxy", "tushare", "old"]
    assert result["facts"][old_field]
    assert result["source"]["source_id"] not in {"tushare", "tushare_proxy"}
    assert [row["source_id"] for row in result["source_trace"][:2]] == ["tushare_proxy", "tushare"]
    assert {row["status"] for row in result["source_trace"][:2]} == {"provider_unavailable" if failed else "no_data"}
    assert "must-not-leak" not in repr(result)


@pytest.mark.parametrize("kind,class_name,old_field,preferred_path", SPECS)
def test_unsupported_market_reaches_existing_fallback(monkeypatch, kind, class_name, old_field, preferred_path):
    order = []
    fake_clients(monkeypatch, order, lambda *_args: pytest.fail("unsupported market queried"))
    skill = skill_with_old_source(monkeypatch, kind, class_name, old_field, order)
    result = skill.run(query="腾讯", symbol="0700.HK", as_of_date=DAY, dependencies=context())
    assert order == ["old"]
    assert [row["status"] for row in result["source_trace"][:2]] == ["not_supported", "not_supported"]


def test_old_bounded_zero_event_observation_survives_empty_text_interfaces(monkeypatch):
    order = []
    fake_clients(monkeypatch, order, lambda *_args: [])
    skill = skill_with_old_source(monkeypatch, "events", "EventsSnapshotSkill", "event_notices", order, verified_empty=True)
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY)
    assert result["facts"]["observation_status"] == "verified_empty"
    assert result["facts"]["observation_window_days"] == 180
    assert result["facts"]["event_notices"] == []
    assert result["degraded"] is False
    assert result["source"]["source_id"] == "cninfo"


def test_policy_does_not_match_today_industry_to_historical_policy(monkeypatch):
    order = []
    fake_clients(monkeypatch, order, lambda source, api, _params: responses("policy", source).get(api, []))
    skill = skill_with_old_source(monkeypatch, "policy", "PolicySnapshotSkill", "policy_signals", order)
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY,
                       dependencies={"0_basic": {"data": {"industry": "半导体设备"}}})
    assert "snippets" not in result["facts"]
    assert result["facts"]["policy_signals"]
    assert any(error["error_type"] == "IndustryContextMissing"
               for row in result["source_trace"][:2] for error in row["interface_errors"])


def test_same_day_future_news_is_excluded_at_explicit_cutoff(monkeypatch):
    order = []
    rows = [
        {"datetime": "2026-09-24 09:00:00", "title": "002371 截止前", "content": "原文"},
        {"datetime": "2026-09-24 15:00:00", "title": "002371 截止后", "content": "原文"},
        {"datetime": "2026-09-25 09:00:00", "title": "002371 未来一天", "content": "原文"},
        {"title": "002371 未知日期", "content": "原文"},
    ]
    fake_clients(monkeypatch, order, lambda _source, api, _params: rows if api == "news" else [])
    skill = skill_with_old_source(monkeypatch, "events", "EventsSnapshotSkill", "event_notices", order)
    cutoff = datetime.fromisoformat("2026-09-24T12:00:00+08:00")
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY, cutoff_at=cutoff)
    assert [row["title"] for row in result["facts"]["recent_news"]] == ["002371 截止前"]
