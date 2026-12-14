"""Endpoint priority reaches every native lane without changing pinned sources."""
from contextlib import nullcontext
from datetime import date
from importlib import import_module
from time import monotonic
from types import SimpleNamespace
from threading import Event

import pytest

from domain_packs.finance_ashare.vendor.uzi_3_9_2 import runtime as host
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import skill_schedule, source_priority


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "")
    monkeypatch.setenv("TUSHARE_PROXY_TOKEN", "")
    return host.Uzi392FetcherRuntime(workspace_root=tmp_path)


@pytest.fixture
def router():
    return import_module("research_system.adapters.vendors.tushare_dimension_router")


@pytest.mark.parametrize("dimension", host.UZI_FETCHER_IDS)
def test_direct_all_dimensions_use_preferred_boundary(runtime, router, monkeypatch, dimension):
    calls = []
    preferred = {"data": {"measured": 1}, "source": "tushare_proxy", "_source": {"provider_id": "tushare_proxy_test"}}

    def collect(dim, ticker, **kwargs):
        calls.append((dim, ticker))
        return preferred

    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    module = import_module(host._FETCHERS[dimension].module)
    monkeypatch.setattr(module, "main", lambda *_a, **_k: pytest.fail("native ran before preferred source"))
    result = runtime.collect(dimension, ticker="002371.SZ")
    assert calls == [(dimension, "002371.SZ")]
    assert result is preferred


@pytest.mark.parametrize("dimension", host.UZI_FETCHER_IDS)
def test_skill_all_dimensions_preserve_fallback_attempts(runtime, router, monkeypatch, dimension):
    calls = []
    source = host._FETCHERS[dimension].module

    def collect(dim, ticker, *, trace, **kwargs):
        calls.append((dim, ticker))
        trace.extend([
            {"provider_id": "tushare_proxy_test", "status": "empty"},
            {"provider_id": "tushare_test", "status": "error", "error_type": "PermissionError"},
        ])
        return None

    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    native = import_module("run_real_test")
    monkeypatch.setattr(native, "run_fetcher", lambda *_a: {"data": {"measured": 2}, "source": "akshare"})
    if source in skill_schedule._BONUSES:
        monkeypatch.setattr(import_module(source), "main", lambda *_a, **_k: {"data": {"measured": 2}, "source": "akshare"})
    key, result, _ = skill_schedule.run_source_job(dimension, "002371.SZ", (source, ("native-argument",), {}))
    assert calls == [(dimension, "002371.SZ")]
    assert key == dimension
    assert result["data"]["measured"] == 2
    assert result["source"] == "akshare"
    assert [row["provider_id"] for row in result["_source_trace"]] == ["tushare_proxy_test", "tushare_test"]


@pytest.mark.parametrize("dimension", host.UZI_FETCHER_IDS)
def test_pipeline_retains_actual_source_and_native_validation(runtime, router, monkeypatch, dimension):
    calls = []

    def collect(dim, ticker, **kwargs):
        calls.append((dim, ticker))
        return {"data": {"name": "北方华创", "price": 1, "fund_managers": ["measured"]},
                "source": "tushare_proxy", "_source": {"provider_id": "tushare_proxy_test"},
                "field_sources": {"price": "tushare_proxy_test"}}

    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    def forbidden(*_args):
        pytest.fail("native should not run for complete preferred result")
    key, result, top = source_priority.run_pipeline_dimension(forbidden, dimension, "002371.SZ")
    assert calls == [(dimension, "002371.SZ")]
    assert key == dimension
    assert result["source"] == "tushare_proxy"
    assert result["_source"]["provider_id"] == "tushare_proxy_test"
    assert result["field_sources"]["price"] == "tushare_proxy_test"
    assert result["_pipeline"]["dim_key"] == dimension
    if dimension == "6_fund_holders":
        assert top["fund_managers"] == ["measured"]


def test_partial_keeps_preferred_values_and_fills_only_holes(router, monkeypatch):
    order = []
    def collect(*_args, **_kwargs):
        order.append("preferred")
        return {"data": {"zero": 0, "flag": False, "nested": {"a": 1, "b": None}, "rows": [1]},
                "source": "tushare_proxy", "_pipeline": {"quality": "partial"},
                "_source": {"provider_id": "tushare_proxy_test"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    def fallback():
        order.append("native")
        return {"data": {"zero": 9, "flag": True, "nested": {"a": 9, "b": 2}, "rows": [2], "extra": 3, "new": {"leaf": 4}}, "source": "akshare"}
    result = source_priority.run_preferred_dimension("1_financials", "002371.SZ", fallback)
    assert order == ["preferred", "native"]
    assert result["data"] == {"zero": 0, "flag": False, "nested": {"a": 1, "b": 2}, "rows": [1], "extra": 3, "new": {"leaf": 4}}
    assert result["field_sources"]["nested.b"] == "akshare"
    assert result["field_sources"]["nested.a"] == "tushare_proxy_test"
    assert result["field_sources"]["new.leaf"] == "akshare"


def test_router_failure_sanitized_and_unconfigured_fallback_unchanged(router, monkeypatch):
    fallback = {"data": {"x": 1}, "source": "original"}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    assert source_priority.prefer_dimension("2_kline", "002371.SZ", lambda: fallback) is fallback
    def failed(*_args, **_kwargs):
        raise RuntimeError("https://example.invalid?token=do-not-persist")
    monkeypatch.setattr(router, "collect_preferred_dimension", failed)
    result = source_priority.prefer_dimension("2_kline", "002371.SZ", lambda: fallback)
    assert "do-not-persist" not in repr(result)
    assert result["_source_trace"][0]["error_type"] == "RuntimeError"


def test_source_boundary_passes_stock_not_industry_to_gateway(runtime):
    boundary = object.__new__(skill_schedule.ProcessSourceBoundary)
    boundary.ticker = "002371.SZ"
    boundary.cancellation = None
    boundary.keys = {"fetch_industry": "7_industry"}
    boundary.mini = set()
    boundary.search_budget = SimpleNamespace(transport=lambda: nullcontext())
    captured = []
    def runner(jobs, **kwargs):
        captured.extend(jobs)
        return [SimpleNamespace(key="7_industry", error=None, value=("7_industry", {"data": {}}, {}))]
    boundary.module = SimpleNamespace(
        _positive_env_float=lambda *_a: 120,
        ProcessJob=lambda key, target, args, **kwargs: SimpleNamespace(key=key, target=target, args=args),
        run_process_jobs=runner,
    )
    boundary("fetch_industry", ("半导体",), {}, monotonic() + 30)
    assert captured[0].args == ("7_industry", "002371.SZ", ("fetch_industry", ("半导体",), {}))


def test_legacy_clone_routes_all_leaves_without_global_mutation(runtime, router, monkeypatch):
    native = import_module("run_real_test")
    seen = []
    def collect(dim, ticker, **kwargs):
        seen.append((dim, ticker))
        return {"data": {"fund_managers": [], "similar_stocks": [], "value": 1}, "source": "tushare_proxy"}
    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    def native_collection(ticker, max_workers, resume):
        import fetch_fund_holders
        import fetch_similar_stocks
        dimensions = {key: run_fetcher(module, (ticker,)) for module, key, _ in native.FETCHER_MAP}
        fetch_fund_holders.main(ticker, limit=None)
        fetch_similar_stocks.main(ticker, top_n=4)
        return {"dimensions": dimensions}
    monkeypatch.setattr(native, "collect_raw_data", native_collection)
    original = native.run_fetcher
    result = source_priority.legacy_collection_with_priority(native, "002371.SZ", max_workers=2, resume=False)
    assert {dim for dim, _ in seen} == set(host.UZI_FETCHER_IDS)
    assert all(ticker == "002371.SZ" for _, ticker in seen)
    assert native.run_fetcher is original
    assert len(result["dimensions"]) == 20


def test_pinned_native_tree_unchanged():
    assert host.verify_vendored_uzi_integrity()["valid"]


def test_macro_native_fallback_searches_growth_and_preserves_existing_fields(runtime, router, monkeypatch):
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    calls = []
    def search(query, **kwargs):
        calls.append((query, kwargs))
        return [{"title": "需求材料", "body": "PMI需求回暖、稳定、利好。", "url": "https://www.stats.gov.cn/test"}]
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", search)
    original = {"data": {"year": 2026, "industry": "半导体", "rate_cycle": "已有利率结果",
                         "web_search_snippets": {"rate_cycle": [{"body": "货币政策材料。", "url": "https://www.pbc.gov.cn/test"}]}}, "source": "web_search:ddgs"}
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", lambda: original)
    assert result["data"]["growth_momentum"] == "利好"
    assert result["data"]["rate_cycle"] == "已有利率结果"
    assert "growth_momentum" not in original["data"]
    assert calls == [("2026 中国 半导体 增长动能 PMI 社融 M2 需求 景气度",
                      {"dim_key": "3_macro", "max_results": 4})]
    assert result["field_sources"]["growth_momentum"]["origin"] == "derived"


def test_macro_growth_keeps_preferred_source_and_native_fills_only_gap(runtime, router, monkeypatch):
    preferred = {"data": {"rate_cycle": "优先结果"}, "source": "tushare_proxy",
                 "_pipeline": {"quality": "partial"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: preferred)
    row = {"title": "需求材料", "body": "需求下行、衰退、利空。", "url": "https://www.stats.gov.cn/test"}
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", lambda *_a, **_k: [row])
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", lambda: {
        "data": {"year": 2026, "industry": "半导体", "rate_cycle": "低优先级结果", "web_search_snippets": {}},
        "source": "web_search:ddgs"})
    assert result["data"]["rate_cycle"] == "优先结果"
    assert result["data"]["growth_momentum"] == "利空"
    assert result["field_sources"]["growth_momentum"]["source_interface"] == "web_search:ddgs"


@pytest.mark.parametrize("rows", [[], [{"error": "timeout"}], [{"body": "", "url": "https://www.gov.cn/test"}]])
def test_macro_growth_empty_search_leaves_gap(runtime, router, monkeypatch, rows):
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", lambda *_a, **_k: rows)
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", lambda: {
        "data": {"year": 2026, "industry": "半导体", "web_search_snippets": {}}, "source": "web_search:ddgs"})
    assert result["data"]["growth_momentum"] == "证据不足"
    assert result["field_sources"]["growth_momentum"]["evidence_status"] == "insufficient"
    assert "growth_momentum" in result["_pipeline"]["data_gaps"]


def test_macro_growth_search_failure_preserves_four_native_fields(runtime, router, monkeypatch):
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    def failed(*_a, **_k):
        raise RuntimeError("secret-must-not-be-recorded")
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", failed)
    fields = {"rate_cycle": "中性", "fx_trend": "利好", "geo_risk": "利空", "commodity": "中性"}
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", lambda: {
        "data": {**fields, "year": 2026, "industry": "半导体", "web_search_snippets": {
            field: [{"body": "已有材料。", "url": "https://www.pbc.gov.cn/test"}] for field in fields}}, "source": "web_search:ddgs"})
    assert all(result["data"][key] == value for key, value in fields.items())
    assert result["data"]["growth_momentum"] == "证据不足"
    assert "secret-must-not-be-recorded" not in repr(result)


def test_macro_growth_historical_fallback_never_searches_current_web(runtime, router, monkeypatch):
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", lambda *_a, **_k: pytest.fail("current web search"))
    original = {"data": {"year": 2026, "industry": "半导体", "web_search_snippets": {}}, "source": "archive"}
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", lambda: original, as_of_date=date(2026, 9, 24))
    assert result["data"]["growth_momentum"] == "证据不足"
    assert "growth_momentum" not in original["data"]


def test_macro_pipeline_revalidates_optional_gap_after_growth_is_filled(runtime, router, monkeypatch):
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: None)
    monkeypatch.setattr(import_module("lib.web_search"), "search_trusted", lambda *_a, **_k: [{
        "title": "需求材料", "body": "PMI需求读数。", "url": "https://www.stats.gov.cn/test"}])
    def target(dim, *_args):
        return dim, {"data": {"year": 2026, "industry": "半导体", "web_search_snippets": {
            field: [{"body": "已有材料。", "url": "https://www.pbc.gov.cn/test"}]
            for field in ("rate_cycle", "fx_trend", "geo_risk", "commodity")},
            "rate_cycle": "中性", "fx_trend": "中性", "geo_risk": "中性", "commodity": "中性"},
            "source": "web_search:ddgs", "_pipeline": {"quality": "partial", "data_gaps": ["growth_momentum"]}}, {}
    _, result, _ = source_priority.run_pipeline_dimension(target, "3_macro", "002371.SZ")
    assert result["data"]["growth_momentum"] == "中性"
    assert result["_pipeline"]["quality"] == "full"
    assert result["_pipeline"]["data_gaps"] == []
    assert result["field_sources"]["growth_momentum"]["origin"] == "derived"


def test_macro_empty_preferred_defaults_do_not_block_native_fallback(runtime, router, monkeypatch):
    from research_system.adapters.vendors.tushare_native_rules import MACRO_FIELDS
    preferred = {"data": {**dict.fromkeys(MACRO_FIELDS, "中性"), "web_search_snippets": {}},
                 "source": "tushare_proxy", "_pipeline": {"quality": "full"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: preferred)
    calls = []
    def fallback():
        calls.append("native")
        return {"data": {"commodity": "利好", "web_search_snippets": {
            "commodity": [{"body": "大宗商品回暖利好。", "url": "https://example.invalid/test"}]}},
            "source": "web_search:ddgs"}
    result = source_priority.prefer_dimension("3_macro", "002371.SZ", fallback)
    assert calls == ["native"]
    assert result["data"]["commodity"] == "利好"
    assert result["field_sources"]["commodity"] == "web_search:ddgs"
    assert result["_pipeline"]["data_gaps"] == [field for field in MACRO_FIELDS if field != "commodity"]
    assert preferred["data"]["commodity"] == "中性"


def test_pipeline_scope_routes_each_leaf_once_and_restores_runner(runtime, router, monkeypatch):
    pipeline = import_module("lib.pipeline.collect")
    seen = []
    def collect(dim, ticker, **kwargs):
        seen.append((dim, ticker))
        return {"data": {"name": "北方华创", "price": 1}, "source": "tushare_proxy"}
    monkeypatch.setattr(router, "collect_preferred_dimension", collect)
    def runner(jobs, **kwargs):
        return [SimpleNamespace(key=job.key, value=job.target(*job.args, **job.kwargs)) for job in jobs]
    monkeypatch.setattr(pipeline, "run_process_jobs", runner)
    jobs = [pipeline.ProcessJob(dim, pipeline._run_fetcher_job, (dim, "002371.SZ"), timeout_sec=30)
            for dim in host.UZI_FETCHER_IDS]
    with host._pipeline_contests_policy_scope(pipeline, policy={}), host._pipeline_source_priority_scope(pipeline):
        results = pipeline.run_process_jobs(jobs, max_workers=1, overall_timeout=30)
    assert seen == [(dim, "002371.SZ") for dim in host.UZI_FETCHER_IDS]
    assert all(result.value[1]["source"] == "tushare_proxy" for result in results)
    assert pipeline.run_process_jobs is runner


def test_native_enrichment_timeout_retains_acquired_data(router, monkeypatch):
    released, stopped = Event(), Event()
    preferred = {"data": {"roe": "16.4%"}, "source": "tushare_proxy", "_pipeline": {"quality": "partial"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: preferred)
    def slow():
        try:
            released.wait(2)
            return {"data": {"roe": "different"}, "source": "akshare"}
        finally:
            stopped.set()
    try:
        with source_priority.source_deadline_scope(monotonic() + 0.12):
            result = source_priority.prefer_dimension("1_financials", "002371.SZ", slow)
        assert result["data"] == {"roe": "16.4%"}
        assert result["_native_fallback_status"] == "timeout"
        assert result["_pipeline"]["quality"] == "partial"
    finally:
        released.set()
        assert stopped.wait(2)


def test_native_fx_uses_request_policy_and_keeps_derivation_metadata(runtime):
    from datetime import date
    from research_system.adapters.vendors.tushare_fx_adapter import FxRates
    from research_system.adapters.vendors.uzi_global_peer_adapter import YahooFxProvider
    source_priority.install_native_provider_priority()
    native = import_module("lib.global_peers")
    settings = SimpleNamespace(tushare_proxy_token="fixture", tushare_proxy_url="https://proxy.example", tushare_token="")
    state = {"settings": settings, "as_of_date": date(2026, 9, 24), "trace": []}
    token = source_priority._NATIVE_PRIORITY.set(state)
    try:
        deadline = monotonic() + 5
        with source_priority.source_deadline_scope(deadline):
            provider = native.YahooFxProvider()
        assert isinstance(provider, YahooFxProvider)
        assert provider.settings is settings
        assert provider.as_of_date == date(2026, 9, 24)
        assert provider.source_trace is state["trace"]
        assert provider.deadline == deadline
        global_provider = native.YahooGlobalPeerProvider(yf_module=SimpleNamespace())
        assert global_provider.settings is settings
        assert global_provider.as_of_date == date(2026, 9, 24)
        assert global_provider.source_trace is state["trace"]
        rates = FxRates({"2025": .1}, metadata={"2025": {"provider": "tushare_proxy", "origin": "derived"}})
        original = {"currency": "HKD", "periods": {"2025-12-31": {"revenue": 100}}}
        converted = native.apply_yearly_fx(original, rates)
        assert converted["periods"]["2025-12-31"]["revenue_base"] == 10
        assert converted["periods"]["2025-12-31"]["revenue"] == 100
        assert converted["fx_provenance"]["2025"]["provider"] == "tushare_proxy"
        assert original["periods"]["2025-12-31"] == {"revenue": 100}
    finally:
        source_priority._NATIVE_PRIORITY.reset(token)


def test_native_exception_retains_acquired_data_without_secret(router, monkeypatch):
    preferred = {"data": {"roe": "16.4%"}, "source": "tushare_proxy", "_pipeline": {"quality": "partial"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: preferred)
    def failed():
        raise ValueError("secret-token-in-request")
    result = source_priority.prefer_dimension("1_financials", "002371.SZ", failed)
    assert result["data"] == preferred["data"]
    assert result["_native_fallback_status"] == "error"
    assert "secret-token" not in repr(result)


def test_source_policy_cache_is_partitioned_without_credential_hashing(tmp_path, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "")
    monkeypatch.setenv("TUSHARE_PROXY_TOKEN", "")
    original = host.Uzi392FetcherRuntime(workspace_root=tmp_path)
    assert original.cache_root == tmp_path / "cache" / "uzi_3_9_2"
    monkeypatch.setenv("TUSHARE_PROXY_URL", "https://proxy.example")
    monkeypatch.setenv("TUSHARE_PROXY_TOKEN", "first-secret")
    first = host.Uzi392FetcherRuntime(workspace_root=tmp_path)
    assert first.cache_root.parent == original.cache_root
    assert first.cache_root.name.startswith("source-priority-v23-")
    assert import_module("lib.cache").CACHE_ROOT == first.cache_root
    monkeypatch.setenv("TUSHARE_PROXY_TOKEN", "second-secret")
    assert host.Uzi392FetcherRuntime(workspace_root=tmp_path).cache_root == first.cache_root
    monkeypatch.setenv("TUSHARE_TOKEN", "official-secret")
    assert host.Uzi392FetcherRuntime(workspace_root=tmp_path).cache_root != first.cache_root
    monkeypatch.setenv("TUSHARE_TOKEN", "")
    monkeypatch.setenv("TUSHARE_PROXY_URL", "https://other-proxy.example")
    assert host.Uzi392FetcherRuntime(workspace_root=tmp_path).cache_root != first.cache_root
    assert "secret" not in str(first.cache_root)


def test_source_policy_cache_reads_dotenv_like_gateway(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("TUSHARE_TOKEN", "TUSHARE_PROXY_TOKEN", "TUSHARE_PROXY_URL"):
        monkeypatch.delenv(name, raising=False)
    assert source_priority.source_policy_cache_key() is None
    env = tmp_path / ".env"
    env.write_text("TUSHARE_PROXY_TOKEN=dotenv-first-secret\nTUSHARE_PROXY_URL=https://proxy.example\n")
    first = source_priority.source_policy_cache_key()
    assert first.startswith("source-priority-v23-")
    env.write_text("TUSHARE_PROXY_TOKEN=dotenv-second-secret\nTUSHARE_PROXY_URL=https://proxy.example\n")
    assert source_priority.source_policy_cache_key() == first
    env.write_text("TUSHARE_PROXY_TOKEN=dotenv-second-secret\nTUSHARE_PROXY_URL=https://changed.example\n")
    assert source_priority.source_policy_cache_key() != first
    assert "secret" not in first


def _enable_native_endpoints(monkeypatch):
    monkeypatch.setenv("TUSHARE_PROXY_TOKEN", "proxy-test-token")
    monkeypatch.setenv("TUSHARE_PROXY_URL", "https://proxy.example")
    monkeypatch.setenv("TUSHARE_TOKEN", "official-test-token")


def test_native_chain_prepends_both_sources_preserving_others(runtime, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    providers = import_module("lib.providers")
    for name in ("remaining_a", "remaining_b"):
        monkeypatch.setitem(providers._REGISTRY, name, SimpleNamespace(name=name, markets=("A", "H"), is_available=lambda: True))
    monkeypatch.setenv("UZI_PROVIDERS_UNLISTED_DIM", "remaining_b,tushare,remaining_a")
    assert [p.name for p in providers.get_provider_chain("unlisted_dim")] == ["tushare_proxy", "tushare", "remaining_b", "remaining_a"]
    assert [p.name for p in providers.get_provider_chain("unlisted_dim", "H")] == ["remaining_b", "remaining_a"]


def test_native_provider_reuses_methods_with_isolated_endpoint_clients(runtime, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    import pandas as pd
    providers = import_module("lib.providers")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    calls = []
    def client(token, *, endpoint, timeout, source_id):
        calls.append((token, endpoint, source_id))
        return SimpleNamespace(stock_basic=lambda **kwargs: pd.DataFrame([{"name": source_id}]))
    monkeypatch.setattr(transport, "create_tushare_client", client)
    first, second = providers.get_provider_chain("basic")[:2]
    assert first.fetch_basic_a("002371")["raw"]["name"] == "tushare_proxy"
    assert second.fetch_basic_a("002371")["raw"]["name"] == "tushare"
    assert calls == [("proxy-test-token", "https://proxy.example", "tushare_proxy"), ("official-test-token", None, "tushare")]
    assert first._pro is not second._pro


def test_native_try_chain_failures_skip_unknown_methods_and_preserve_fallback(runtime, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    import pandas as pd
    providers = import_module("lib.providers")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    calls = []
    def client(token, *, endpoint, timeout, source_id):
        calls.append(source_id)
        def fail(**kwargs):
            raise ValueError("do-not-record-secret")
        return SimpleNamespace(stock_basic=fail if endpoint else lambda **kwargs: pd.DataFrame())
    monkeypatch.setattr(transport, "create_tushare_client", client)
    monkeypatch.setitem(providers._REGISTRY, "remaining", SimpleNamespace(name="remaining", markets=("A",), is_available=lambda: True,
        fetch_basic_a=lambda **kwargs: {"ok": True, "raw": {"name": "remaining"}}, custom_method=lambda: "custom"))
    monkeypatch.setenv("UZI_PROVIDERS_BASIC", "remaining")
    assert providers.try_chain("fetch_basic_a", "basic", code="002371")[1] == "remaining"
    assert calls == ["tushare_proxy", "tushare"]
    assert providers.try_chain("custom_method", "basic") == ("custom", "remaining")
    assert len(calls) == 2


def test_native_kline_precedes_original_chain_and_deduplicates_gateway(runtime, router, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    import pandas as pd
    sources = import_module("lib.data_sources")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    calls = []
    def client(token, *, endpoint, timeout, source_id):
        calls.append(source_id)
        return SimpleNamespace(daily=lambda **kwargs: pd.DataFrame([{"trade_date": "20260924", "close": 1}]))
    monkeypatch.setattr(transport, "create_tushare_client", client)
    ticker = SimpleNamespace(code="002371", full="002371.SZ", market="A")
    rows = sources._kline_a_share_chain(ticker, "daily", "20260101", "")
    assert rows[0]["收盘"] == 1
    assert calls == ["tushare_proxy"]
    calls.clear()
    # The native fallback probes the same method through its provider chain;
    # gateway attempts should already have exhausted these two endpoints.
    def gateway(*args, trace, **kwargs):
        trace.extend({"source_id": source, "status": "provider_unavailable"} for source in ("tushare_proxy", "tushare"))
        return None
    monkeypatch.setattr(router, "collect_preferred_dimension", gateway)
    providers = import_module("lib.providers")
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "")
    def fallback():
        for provider in providers.get_provider_chain("kline")[:2]:
            with pytest.raises(providers.ProviderError, match="already attempted"):
                provider.fetch_kline_a(code="002371")
        return {"data": {"from_native": True}}
    result = source_priority.prefer_dimension("2_kline", "002371.SZ", fallback)
    assert result["data"]["from_native"]
    assert calls == []


def test_direct_enrichment_uses_existing_budget_without_new_timeout(router, monkeypatch):
    preferred = {"data": {"first": 1}, "_pipeline": {"quality": "partial"}}
    monkeypatch.setattr(router, "collect_preferred_dimension", lambda *_a, **_k: preferred)
    seen = []
    original = source_priority._bounded_enrichment
    def inspect(fallback, *, timeout):
        seen.append(timeout)
        return original(fallback, timeout=timeout)
    monkeypatch.setattr(source_priority, "_bounded_enrichment", inspect)
    result = source_priority.prefer_dimension("1_financials", "002371.SZ", lambda: {"data": {"second": 2}})
    assert seen == [None]
    assert result["data"] == {"first": 1, "second": 2}


def test_source_deadline_starts_at_spawn_after_queueing(monkeypatch):
    import pickle
    monkeypatch.setattr(source_priority.time, "monotonic", lambda: 10.0)
    budget = source_priority.SourceDeadline(120.0, 200.0)
    monkeypatch.setattr(source_priority.time, "monotonic", lambda: 50.0)
    assert pickle.loads(pickle.dumps(budget)) == 170.0
    monkeypatch.setattr(source_priority.time, "monotonic", lambda: 190.0)
    assert pickle.loads(pickle.dumps(budget)) == 200.0


def test_native_kline_units_adjustment_and_explicit_exchange(runtime, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    import pandas as pd
    providers = import_module("lib.providers")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    symbols = []
    def daily(**kwargs):
        symbols.append(kwargs["ts_code"])
        return pd.DataFrame([
            {"trade_date": "20260924", "close": 10, "amount": 12.5, "vol": 4},
            {"trade_date": "20260923", "close": 10, "amount": 2, "vol": 3},
        ])
    client = SimpleNamespace(daily=daily, adj_factor=lambda **kwargs: pd.DataFrame([
        {"trade_date": "20260923", "adj_factor": 1}, {"trade_date": "20260924", "adj_factor": 2},
    ]))
    monkeypatch.setattr(transport, "create_tushare_client", lambda *_a, **_k: client)
    provider = providers.get_provider_chain("kline")[0]
    rows = provider.fetch_kline_a("000001.SH", adjust="qfq")
    assert symbols == ["000001.SH"]
    assert [row["收盘"] for row in rows] == [5, 10]
    assert [row["成交额"] for row in rows] == [2000, 12500]
    assert [row["成交量"] for row in rows] == [3, 4]
    assert provider._ts_code("920001") == "920001.BJ"
    assert provider._ts_code("000001.SZ") == "000001.SZ"


@pytest.mark.parametrize("factors", [[], [{"trade_date": "20260923", "adj_factor": 1}], [{"trade_date": "20260924", "adj_factor": 0}]])
def test_native_kline_missing_adjustment_falls_to_remaining_provider(runtime, monkeypatch, factors):
    _enable_native_endpoints(monkeypatch)
    import pandas as pd
    providers = import_module("lib.providers")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    calls = []
    def client(*_args, source_id, **_kwargs):
        calls.append(source_id)
        return SimpleNamespace(daily=lambda **kwargs: pd.DataFrame([{"trade_date": "20260924", "close": 10}]),
                               adj_factor=lambda **kwargs: pd.DataFrame(factors))
    monkeypatch.setattr(transport, "create_tushare_client", client)
    monkeypatch.setitem(providers._REGISTRY, "remaining", SimpleNamespace(name="remaining", markets=("A",), is_available=lambda: True,
        fetch_kline_a=lambda **kwargs: [{"收盘": 7}]))
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "remaining")
    rows, source = providers.try_chain("fetch_kline_a", "kline", code="000001.SZ", adjust="qfq")
    assert rows == [{"收盘": 7}] and source == "remaining"
    assert calls == ["tushare_proxy", "tushare"]


def test_native_kline_weekly_skips_daily_api(runtime, monkeypatch):
    _enable_native_endpoints(monkeypatch)
    providers = import_module("lib.providers")
    transport = import_module("research_system.adapters.vendors.tushare_client")
    monkeypatch.setattr(transport, "create_tushare_client", lambda *_a, **_k: pytest.fail("weekly must not call daily"))
    for provider in providers.get_provider_chain("kline")[:2]:
        with pytest.raises(providers.ProviderError):
            provider.fetch_kline_a("000001.SZ", period="weekly")
