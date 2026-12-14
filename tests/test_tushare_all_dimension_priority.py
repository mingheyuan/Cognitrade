from datetime import date
from unittest.mock import patch
from threading import Event
from time import monotonic

from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.provider_execution import execute_provider_chain
from research_system.adapters.vendors.provider_registry import ProviderSpec
from research_system.runtime.platform.settings import Settings
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension


class Frame:
    empty = True
    def to_dict(self, *_): return []


class Client:
    def __init__(self, source, calls): self.source, self.calls = source, calls
    def query(self, api, **params):
        self.calls.append((self.source, api))
        return Frame()


def test_previously_skipped_dimensions_really_attempt_both_sources_before_fallback(tmp_path):
    settings = Settings.from_env(tmp_path).model_copy(update={
        "tushare_proxy_token": "proxy-private", "tushare_token": "official-private",
        "tushare_proxy_url": "https://proxy.example.test",
    })
    dimensions = ("3_macro", "4_peers", "5_chain", "8_materials", "9_futures", "13_policy",
                  "14_moat", "15_events", "17_sentiment", "18_trap", "similar_stocks")
    for dimension in dimensions:
        calls = []
        def factory(*_, **kwargs): return Client(kwargs["source_id"], calls)
        def fallback():
            calls.append(("legacy", "fallback"))
            return {"data": {"native_only": 42}, "source": "existing-native"}
        with patch.object(router, "create_tushare_client", side_effect=factory):
            result = run_preferred_dimension(dimension, "002371.SZ", fallback,
                settings=settings, as_of_date=date(2026, 9, 24))
        sources = [source for source, _ in calls]
        assert "tushare_proxy" in sources, (dimension, calls)
        assert "tushare" in sources, (dimension, calls)
        assert max(i for i, s in enumerate(sources) if s == "tushare_proxy") < sources.index("tushare")
        assert sources[-1] == "legacy"
        assert result["data"]["native_only"] == 42
        assert not any(row.get("reason") == "dimension_adapter_not_implemented" for row in result["_source_trace"])


def test_contests_defers_same_contract_to_original_source_without_fake_market_proxy(tmp_path):
    settings = Settings.from_env(tmp_path).model_copy(update={"tushare_proxy_token": "p", "tushare_token": "o"})
    with patch.object(router, "create_tushare_client") as factory:
        result = run_preferred_dimension("19_contests", "002371.SZ",
            lambda: {"data": {"results": [{"contest": "actual contest"}]}}, settings=settings)
    factory.assert_not_called()
    assert result["data"]["results"][0]["contest"] == "actual contest"
    assert {row["reason"] for row in result["_source_trace"]} == {"no_equivalent_api"}


def provider(name):
    return ProviderSpec(provider_id=name, source_id=name, vendor_name=name,
                        markets=("cn_equity",), dims=("market",), access="http")


def test_core_chain_preserves_preferred_zero_fills_holes_and_keeps_legacy_tail():
    calls = []
    def loader(name, data):
        def run(): calls.append(name); return data
        return run
    providers = [provider(name) for name in ("tushare_proxy", "tushare", "akshare", "efinance")]
    result = execute_provider_chain(providers=providers, merge_preferred=True, loaders={
        "tushare_proxy": loader("proxy", {"quote": {"value": 0, "pe": None}}),
        "tushare": loader("official", {"quote": {"value": 999, "pe": 12}}),
        "akshare": loader("akshare", {"quote": {"pe": 99, "name": "company"}}),
        "efinance": loader("efinance", {"should_not_be_called": True}),
    })
    assert calls == ["proxy", "official", "akshare"]
    assert result.facts["quote"] == {"value": 0, "pe": 12, "name": "company"}
    assert result.field_sources == {"quote.value": "tushare_proxy", "quote.pe": "tushare", "quote.name": "akshare"}
    assert result.fallback_applied


def test_unconfigured_preferred_sources_leave_existing_results_and_short_circuit_unchanged():
    original = {"zero": 0, "optional": None, "rows": []}
    calls = []
    result = execute_provider_chain(providers=[provider("akshare"), provider("efinance")], merge_preferred=True,
        loaders={"akshare": lambda: original, "efinance": lambda: calls.append("unexpected")})
    assert result.facts == {**original, "availability": "available"}
    assert calls == []


def test_verified_zero_event_window_is_not_backfilled_with_conflicting_events():
    calls = []
    facts = {"observation_status": "verified_empty", "lhb_count_30d": 0, "buy_detail": [], "sell_detail": []}
    result = execute_provider_chain(providers=[provider("tushare_proxy"), provider("tushare"), provider("akshare")],
        merge_preferred=True, loaders={"tushare_proxy": lambda: facts,
            "tushare": lambda: calls.append("unexpected"), "akshare": lambda: calls.append("unexpected")})
    assert result.facts["buy_detail"] == [] and result.facts["lhb_count_30d"] == 0
    assert result.field_sources["buy_detail"] == "tushare_proxy"
    assert calls == []


def test_different_lhb_dates_do_not_combine_seat_details_and_event_counts():
    result = execute_provider_chain(providers=[provider("tushare_proxy"), provider("tushare")], merge_preferred=True,
        loaders={"tushare_proxy": lambda: {"observation_status": "verified_non_empty", "latest_lhb_date": "20260924", "lhb_count_30d": 1, "buy_detail": []},
                 "tushare": lambda: {"observation_status": "verified_non_empty", "latest_lhb_date": "20260923", "lhb_count_30d": 2, "buy_detail": [{"seat": "other date"}]}})
    assert result.facts["latest_lhb_date"] == "20260924"
    assert result.facts.get("buy_detail", []) == []
    assert result.facts["lhb_count_30d"] == 1


def test_existing_deadline_retains_preferred_data_if_optional_source_hangs():
    from research_system.adapters.vendors.uzi_request_timeout import uzi_request_timeout_scope
    release = Event()
    def blocked(): release.wait(timeout=2); return {"price": 99}
    start = monotonic()
    try:
        with uzi_request_timeout_scope(total_timeout_seconds=0.2):
            result = execute_provider_chain(providers=[provider("tushare_proxy"), provider("akshare")], merge_preferred=True,
                loaders={"tushare_proxy": lambda: {"price": 10}, "akshare": blocked})
        assert result.facts["price"] == 10
        assert result.trace[-1]["error_type"] == "TimeoutError"
        assert monotonic()-start < 1
    finally:
        release.set()
