from datetime import date, datetime, timezone
from importlib import import_module
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from research_system.adapters.vendors import uzi_policy_search as policy
from research_system.market_data.contracts import cutoff_at_for_date

DAY = date(2026, 9, 24)
URL = "https://www.gov.cn/fictional-policy/"
COLLECT = policy.collect_policy_search


class Page:
    status_code = 200

    def __init__(self, published="2026-09-23", modified=""):
        self.content = (f'<meta name="pubdate" content="{published}">'
                        f'<meta property="article:modified_time" content="{modified}">').encode()

    def raise_for_status(self):
        pass

    def iter_content(self, **_):
        yield self.content

    def close(self):
        pass


def collect(*, search=None, page=None, **kwargs):
    return COLLECT(industry="半导体设备", as_of_date=DAY,
        workspace_root="/unused", search=search or (lambda *a, **k: [
            {"title": "测试政策", "body": "支持、鼓励，给予补贴。", "url": URL}]),
        http=SimpleNamespace(get=lambda *a, **k: page or Page()), **kwargs)


def test_four_native_topics_bounds_full_inputs_and_display_limits():
    calls = []
    def search(query, **kwargs):
        calls.append((query, kwargs))
        return [{"title": "标题" * 100, "body": "普通内容" * 80, "url": URL + str(i)} for i in range(3)] + [
            {"title": "仅用于判断的第四篇", "body": "支持、鼓励、补贴", "url": URL + "4"}]
    result = collect(search=search)
    assert len(calls) == 4
    assert [trace["topic"] for trace in result["_source_trace"]] == list(policy.FIELDS)
    for query, args in calls:
        assert "2026 半导体设备" in query
        assert "after:2025-09-24 before:2026-09-25" in query
        assert args == {"dim_key": "13_policy", "max_results": 4}
    assert all(result["data"][field] == "积极" for field in policy.FIELDS)
    for field in policy.FIELDS:
        assert len(result["data"]["policy_search_inputs"][field]) == 4
        rows = result["data"]["snippets"][field]
        assert len(rows) == 3 and all(len(r["body"]) == 200 and len(r["title"]) == 80 for r in rows)
        assert all(r["published_at"] and r["publication_proof"] for r in rows)


@pytest.mark.parametrize("page,reason", [
    (Page("2026-09-25"), "source_after_cutoff"),
    (Page("2026-09-23", "2026-10-01"), "source_after_cutoff"),
    (Page(""), "source_publication_unknown"),
    (Page("2024-01-01"), "source_outside_window"),
])
def test_invalid_dates_never_become_neutral_or_present_snippets(page, reason):
    result = collect(page=page)
    assert result["data"]["snippets"] == {}
    assert all(result["data"][field] == "—" for field in policy.FIELDS)
    assert all(row["rejections"][0]["reason"] == reason for row in result["_source_trace"])


def test_same_day_intraday_cutoff_is_strict():
    cutoff = datetime.fromisoformat("2026-09-24T12:00:00+08:00")
    assert collect(page=Page("2026-09-24 09:00:00"), cutoff_at=cutoff)["data"]["snippets"]
    assert not collect(page=Page("2026-09-24 15:00:00"), cutoff_at=cutoff)["data"]["snippets"]
    assert not collect(page=Page("2026-09-24"), cutoff_at=cutoff)["data"]["snippets"]


def test_one_failed_topic_does_not_hide_other_results_and_messages_are_safe():
    def search(query, **kwargs):
        if "反垄断" in query:
            raise RuntimeError("private-transport-secret")
        return [{"title": "测试", "body": "处罚、限制、收紧", "url": URL}]
    result = collect(search=search)
    assert [result["data"][key] for key in policy.FIELDS] == ["收紧"] * 3 + ["—"]
    assert result["_source_trace"][-1]["status"] == "provider_unavailable"
    assert "private-transport-secret" not in repr(result)


def test_budget_and_cancellation_are_distinguished_without_network():
    def forbidden(*a, **k):
        pytest.fail("network ran after cancellation/deadline")
    expired = collect(search=forbidden, deadline_at=monotonic() - 1)
    assert {r["status"] for r in expired["_source_trace"]} == {"budget_exhausted"}
    cancel = Event(); cancel.set()
    cancelled = collect(search=forbidden, cancellation=cancel)
    assert {r["status"] for r in cancelled["_source_trace"]} == {"cancelled"}


def test_complete_query_cache_separates_topics_industries_dates_and_reuses_exact_query(tmp_path, monkeypatch):
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime
    from research_system.adapters.vendors.uzi_search_cache import install_native_search_cache_identity
    Uzi392FetcherRuntime(workspace_root=tmp_path)
    module = import_module("lib.web_search")
    calls = []
    monkeypatch.setattr(module, "_ddg_search", lambda query, **kwargs: calls.append(query) or [{"body": query}])
    monkeypatch.setattr(module, "_budget_allows", lambda: True)
    monkeypatch.setattr(import_module("lib.cache"), "NO_CACHE", False)
    queries = [f"2026 半导体设备 {topic} after:2025-09-24 before:2026-09-25" for topic in
               ("国家政策 扶持 利好", "政府补贴 税收优惠", "监管 合规 风险", "反垄断 调查")]
    queries += [queries[0].replace("半导体设备", "银行"), queries[0].replace("09-25", "09-26")]
    rows = [module.search_trusted(q, dim_key="13_policy", max_results=4) for q in queries]
    assert len(calls) == 6 and len({call[:100] for call in calls}) == 1
    assert len({row[0]["body"] for row in rows}) == 6
    install_native_search_cache_identity()
    assert module.search_trusted(queries[0], dim_key="13_policy", max_results=4) == rows[0]
    assert len(calls) == 6
    module.search_trusted(queries[0], dim_key="13_policy", max_results=3)
    assert len(calls) == 7


def test_historical_skill_priority_search_and_native_ingestion(tmp_path, monkeypatch):
    from domain_packs.finance_ashare.skills.policy_snapshot.skill import PolicySnapshotSkill
    from domain_packs.finance_ashare.tools.snapshot_collector import _annotate_point_in_time_snapshot
    from research_system.adapters.vendors import tushare_dimension_router as router
    from research_system.market_data.native_field_contracts import native_field_quality
    order = []
    def preferred(*args, trace, **kwargs):
        order.extend(["proxy", "official"])
        trace.extend([{"source_id": source, "provider_id": source, "status": "provider_unavailable"}
                      for source in ("tushare_proxy", "tushare")])
        return None
    monkeypatch.setattr(router, "collect_preferred_dimension", preferred)
    monkeypatch.setattr(policy, "collect_policy_search", lambda **kwargs: order.append("search") or collect())
    skill = PolicySnapshotSkill(provider_registry=SimpleNamespace(settings=SimpleNamespace(workspace_root=tmp_path),
                                                                   get_provider_chain=lambda *a: []))
    monkeypatch.setattr(skill.adapter, "get_policy_snapshot", lambda **k: order.append("cninfo") or {
        "policy_signals": [], "regulatory_signals": [], "policy_query_status": "empty"})
    result = skill.run(query="北方华创", symbol="002371.SZ", as_of_date=DAY,
        cutoff_at=cutoff_at_for_date(DAY, "Asia/Shanghai"), dependencies={"0_basic": {
            "data": {"industry": "半导体设备"}, "_pit_context": {"safe": True, "requested_as_of_date": DAY.isoformat()}}})
    assert order == ["proxy", "official", "search", "cninfo"]
    assert len([r for r in result["source_trace"] if r.get("topic")]) == 4
    result = _annotate_point_in_time_snapshot(result, snapshot_type="policy", as_of_date=DAY,
                                            cutoff_at=cutoff_at_for_date(DAY, "Asia/Shanghai"))
    data = result["facts"]["_uzi_raw_result"]["data"]
    assert native_field_quality("13_policy", {"raw": data})["quality"] == "full"
    assert len(data["snippets"]) == 4
    assert result["facts"]["availability"] == "available"
