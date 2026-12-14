"""Fictional search transports exercise actual native rules and persistence."""
from copy import deepcopy
from datetime import date
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from research_system.market_data import native_macro, preferred_archive_sources
from research_system.market_data.contracts import canonical_hash, cutoff_at_for_date
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from tests.market_data.test_preferred_archive_sources import setup
from tests.market_data.test_macro_derivation import AS_OF, SYMBOL, harness, seed  # noqa: F401

DAY = date(2026, 9, 24)
URL = "https://www.pbc.gov.cn/fictional-native-search"
ACQUIRE = native_macro.acquire_search_macro


class Response:
    status_code = 200

    def __init__(self, published="2026-09-23", modified=None):
        self.content = (f'<meta name="pubdate" content="{published}">' +
                        (f'<meta property="article:modified_time" content="{modified}">' if modified else "")).encode()

    def raise_for_status(self):
        pass

    def iter_content(self, **_):
        yield self.content

    def close(self):
        pass


def collect(*, search=None, response=None, cancellation=None, deadline=None):
    http = SimpleNamespace(get=lambda *_a, **_k: response or Response())
    return ACQUIRE(symbol="002371.SZ", basic={"industry": "虚构测试行业"},
        as_of_date=DAY, cutoff_at=cutoff_at_for_date(DAY, "Asia/Shanghai"), workspace_root="/unused",
        deadline_at=deadline or monotonic() + 30, cancellation=cancellation or Event(),
        search=search or (lambda *_a, **_k: [{"title": "虚构材料", "body": "PMI需求回暖、宽松、稳定、利好。", "url": URL}]),
        http=http)


def test_historical_search_runs_all_native_topics_and_growth_with_date_bounds():
    calls = []
    def search(query, **kwargs):
        calls.append((query, kwargs))
        return [{"title": "虚构材料", "body": "PMI需求回暖、宽松、稳定、利好。", "url": URL}]
    result = collect(search=search)
    assert len(calls) == 7
    assert [row["topic"] for row in result["trace"]] == list(native_macro.QUERIES)
    assert all("before:2026-09-25" in query and "after:2025-09-24" in query for query, _ in calls)
    assert [args["trusted"] for _, args in calls] == [True] * 3 + [False] * 3 + [True]
    assert all(args["max_results"] == 4 for _, args in calls)
    data = result["result"]["data"]
    assert data["rate_cycle"] == "利好（2026 货币政策）"
    assert data["growth_momentum"] == "利好"
    assert {"fx_trend", "geo_risk", "commodity"} <= data.keys()
    assert not result["historical_search_index_replayed"]
    assert not result["historical_summary_version_proven"]


def test_native_truncated_cache_does_not_mix_topics_or_historical_dates():
    cache, calls = {}, []
    def search(query, *, max_results, cache_key_prefix):
        calls.append((query, max_results, cache_key_prefix))
        key = f"{cache_key_prefix}__{query[:100]}__n{max_results}"
        return cache.setdefault(key, [{"body": query}])
    transport = SimpleNamespace(search=search,
        trusted_domains_for=lambda _: (*native_macro.TRUSTED_DOMAINS, "cs.com.cn"))
    queries = ("中国 利率 after:2025-09-24 before:2026-09-25",
               "人民币 汇率 after:2025-09-24 before:2026-09-25",
               "中国 利率 after:2025-09-28 before:2026-09-29")
    results = [native_macro._native_topic_search(transport, query, trusted=True, max_results=4)
               for query in queries]
    assert len({query[:100] for query, _, _ in calls}) == 1  # Original native cache collides.
    assert len(cache) == 3
    assert len({rows[0]["body"] for rows in results}) == 3
    assert all("site:cs.com.cn" not in query and maximum == 4 for query, maximum, _ in calls)
    again = native_macro._native_topic_search(transport, queries[0], trusted=True, max_results=4)
    assert again is results[0] and len(cache) == 3
    plain = native_macro._native_topic_search(transport, queries[0], trusted=False, max_results=4)
    assert plain[0]["body"] == queries[0] and len(cache) == 4


@pytest.mark.parametrize("response,reason", [(Response("2026-09-25"), "source_after_cutoff"),
    (Response("2026-09-23", "2026-10-01"), "source_after_cutoff"),
    (Response(""), "source_publication_unknown"), (Response("2024-01-01"), "source_outside_window")])
def test_future_modified_unknown_and_outside_window_sources_remain_missing(response, reason):
    result = collect(response=response)
    assert result["result"] is None
    assert not result["evidence"]
    assert all(row["rejections"][0]["reason"] == reason for row in result["trace"])


def test_native_summary_limits_and_trusted_domain_scope_survive():
    def search(*_a, **_k):
        return [{"title": "标题" * 100, "body": "稳定利好" + "正文" * 200, "url": URL + str(i)} for i in range(4)]
    result = collect(search=search)
    for rows in result["result"]["data"]["web_search_snippets"].values():
        assert len(rows) == 3
        assert all(len(row["body"]) == 200 and len(row["title"]) == 80 for row in rows)
    other = collect(search=lambda *_a, **_k: [{"title": "虚构", "body": "稳定利好", "url": "https://example.invalid/test"}])
    assert not other["result"]["data"]["web_search_snippets"]["rate_cycle"]
    assert other["result"]["data"]["web_search_snippets"]["geo_risk"]


def test_priority_merge_persists_search_input_without_overwriting_tushare(monkeypatch):
    task, packet, gap = setup("3_macro")
    receipt = packet["preferred_source"]
    receipt["result"]["data"]["rate_cycle"] = "TuShare优先结果"
    monkeypatch.setattr(native_macro, "acquire_search_macro", lambda **_: collect())
    receipt = preferred_archive_sources.complete_macro_source_fallback(receipt, basic={}, as_of_date=DAY,
        exchange_timezone="Asia/Shanghai", settings=SimpleNamespace(workspace_root="/unused"),
        deadline_at=monotonic() + 30, cancellation=Event())
    packet["preferred_source"] = receipt
    result = preferred_archive_sources.merge_preferred_archive_ingest(gap, packet=packet, task=task,
        as_of_date=DAY, registry=DEFAULT_DIMENSION_REGISTRY)
    data = result.payload["_uzi_raw_result"]["data"]
    assert data["rate_cycle"] == "TuShare优先结果"
    assert data["observations"]
    assert data["growth_momentum"] == "利好"
    assert result.query_manifest["source_trace"][0]["source_id"] == "tushare_proxy"
    assert result.query_manifest["source_trace"][1]["source_id"] == "ddgs"
    assert any(row.source_kind == "web_search_summary" for row in result.evidence)
    assert result.field_sources["growth_momentum"]["provider"] == native_macro.SEARCH_VERSION


def test_unavailable_tushare_can_be_filled_by_search_and_failures_preserve_inputs(monkeypatch):
    task, packet, gap = setup("3_macro")
    packet["preferred_source"]["result"] = None
    monkeypatch.setattr(native_macro, "acquire_search_macro", lambda **_: collect())
    receipt = preferred_archive_sources.complete_macro_source_fallback(packet["preferred_source"], basic={}, as_of_date=DAY,
        exchange_timezone="Asia/Shanghai", settings=SimpleNamespace(workspace_root="/unused"),
        deadline_at=monotonic() + 30, cancellation=Event())
    assert receipt["result"]["_source"]["source_id"] == "ddgs"
    def fail(**_):
        raise RuntimeError("private-transport-detail-must-not-leak")
    monkeypatch.setattr(native_macro, "acquire_search_macro", fail)
    task, packet, _ = setup("3_macro")
    before = deepcopy(packet["preferred_source"]["result"])
    receipt = preferred_archive_sources.complete_macro_source_fallback(packet["preferred_source"], basic={}, as_of_date=DAY,
        exchange_timezone="Asia/Shanghai", settings=SimpleNamespace(workspace_root="/unused"),
        deadline_at=monotonic() + 30, cancellation=Event())
    assert receipt["result"]["data"] == before["data"]
    assert receipt["result"]["_source_trace"][-1]["source_id"] == "ddgs"
    assert "private-transport-detail" not in repr(receipt)


def test_complete_preferred_fields_and_cancellation_do_not_search(monkeypatch):
    task, packet, _ = setup("3_macro")
    receipt = packet["preferred_source"]
    receipt["result"]["data"].update({key: "已有" for key in ("rate_cycle", "fx_trend", "geo_risk", "commodity", "growth_momentum")})
    monkeypatch.setattr(native_macro, "acquire_search_macro", lambda **_: pytest.fail("complete source searched"))
    assert preferred_archive_sources.complete_macro_source_fallback(receipt, basic={}, as_of_date=DAY,
        exchange_timezone="Asia/Shanghai", settings=SimpleNamespace(workspace_root="/unused"),
        deadline_at=monotonic() + 30, cancellation=Event()) is receipt
    cancel = Event(); cancel.set()
    assert not collect(cancellation=cancel, search=lambda *_a, **_k: pytest.fail("cancelled search ran"))["trace"]
    assert not collect(deadline=monotonic() - 1, search=lambda *_a, **_k: pytest.fail("late search ran"))["trace"]


def test_real_historical_job_searches_and_persists_without_archive_opt_in(harness, monkeypatch):  # noqa: F811
    from sqlalchemy import select
    from research_system.market_data import collection
    from research_system.market_data.models import MarketDataCollectionTaskResult
    from research_system.market_data.repository import MarketDataRepository

    seed(harness, documents=False)
    def preferred(**kwargs):
        _, packet, _ = setup("3_macro")
        receipt = deepcopy(packet["preferred_source"])
        receipt.pop("binding_hash")
        receipt.update(symbol=kwargs["symbol"], as_of_date=kwargs["as_of_date"].isoformat())
        receipt["result"]["ticker"] = kwargs["symbol"]
        receipt["result"]["fallback"] = False
        receipt["result"]["data"]["observations"][0]["date"] = AS_OF.isoformat()
        receipt["trace"].append({"source_id": "tushare", "status": "provider_unavailable"})
        receipt["result"]["_source_trace"] = deepcopy(receipt["trace"])
        return {**receipt, "binding_hash": canonical_hash(receipt)}
    monkeypatch.setattr(preferred_archive_sources, "acquire_preferred_archive_source", preferred)
    http = SimpleNamespace(get=lambda *_a, **_k: Response("2026-08-19"))
    calls = []
    def search(query, **_):
        calls.append(query)
        return [{"title": "虚构测试", "body": "PMI需求回暖、稳定、利好。", "url": URL}]
    monkeypatch.setattr(native_macro, "acquire_search_macro", lambda **kwargs: ACQUIRE(**kwargs, search=search, http=http))
    def unused(*_a, **_k):
        pytest.fail("macro should use preferred sources then native search")
    monkeypatch.setattr(collection, "collect_snapshots", unused)
    service = collection.MarketDataCollectionCoordinator(harness.database, collector=unused,
        settings=SimpleNamespace(workspace_root=harness.root))
    try:
        job = service.create_job(tenant_id="offline", user_id="offline", actor_id="offline",
            symbols=[SYMBOL], start_date=AS_OF, end_date=AS_OF, dimensions=["3_macro"],
            mode="force_all", include_research_archive=False, publish_when_complete=False, submit=False)
        service.run_job_now(job["id"])
        result = service.get_job(job["id"], tenant_id="offline", user_id="offline")
        assert len(calls) == 7, result
        failed = result["tasks"][0]
        assert failed["status"] in {"succeeded", "partial"}, (failed.get("error_code"), failed.get("error_message"), failed.get("failure_kind"))
        with harness.database.session() as session:
            task_result = session.scalar(select(MarketDataCollectionTaskResult).where(
                MarketDataCollectionTaskResult.task_id == result["tasks"][0]["id"]))
            repo = MarketDataRepository(session)
            snapshot = repo.require_snapshot(task_result.snapshot_id)
            data = snapshot.payload_json["_uzi_raw_result"]["data"]
            assert all(data.get(key) for key in ("rate_cycle", "fx_trend", "geo_risk", "commodity", "growth_momentum"))
            traces = snapshot.query_manifest_json["source_trace"]
            assert [row["source_id"] for row in traces[:3]] == ["tushare_proxy", "tushare", "ddgs"]
            assert any(row.source_kind == "web_search_summary" for row in repo.list_snapshot_evidence(snapshot.id))
    finally:
        service.close()
