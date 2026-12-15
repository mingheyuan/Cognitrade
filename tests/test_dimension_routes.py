"""Offline invariants of the ordered, immutable provider catalogue."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from research_system.adapters.vendors.institutional_query_budget import (
    CAPITAL_FLOW_COLLECTOR_BUDGET_SECONDS,
)
from research_system.adapters.vendors.provider_registry import (
    DIMENSION_ROUTES,
    VendorProviderRegistry,
)
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.historical import HISTORICAL_CAPABILITIES
from research_system.runtime.platform.settings import Settings


def test_catalogue_is_exhaustive_and_has_stable_priorities(tmp_path: Path) -> None:
    registry = VendorProviderRegistry(Settings.from_env(tmp_path))
    names: list[str] = []
    for dimension, route in DIMENSION_ROUTES.items():
        assert route.providers
        assert [v.priority for v in route.providers] == sorted(v.priority for v in route.providers)
        for candidate in route.providers:
            assert candidate.dims == (dimension,)
            assert registry.get(candidate.provider_id) == candidate
            names.append(candidate.provider_id)
    assert len(set(names)) == len(names)
    assert set(names) == {v.provider_id for v in registry.list_all()}


def test_native_dimensions_keep_historical_eligibility_and_source_order() -> None:
    contracts = {c.snapshot_type: c.dimension for c in DEFAULT_DIMENSION_REGISTRY}
    assert set(contracts) == {
        dim for dim, route in DIMENSION_ROUTES.items() if route.timeout_seconds is not None
    }
    for name, dimension in contracts.items():
        route = DIMENSION_ROUTES[name]
        assert [p.source_id for p in route.providers[:2]] == ["tushare_proxy", "tushare"]
        assert route.supports_history == HISTORICAL_CAPABILITIES[dimension].can_reconstruct
    assert not DIMENSION_ROUTES["contests"].supports_history
    assert DIMENSION_ROUTES["contests"].providers[0].data_support == "no_equivalent_api"
    assert DIMENSION_ROUTES["capital_flow"].timeout_seconds == CAPITAL_FLOW_COLLECTOR_BUDGET_SECONDS
    assert DIMENSION_ROUTES["governance"].timeout_seconds == 180.0
    assert DIMENSION_ROUTES["fund_holders"].timeout_seconds == 120.0
    assert {dim for dim, route in DIMENSION_ROUTES.items() if route.recoverable} == {
        "market",
        "kline",
        "valuation",
        "lhb",
        "governance",
        "capital_flow",
    }


def test_registry_settings_and_availability_are_resolved_per_query(tmp_path: Path) -> None:
    settings = Settings.from_env(tmp_path).model_copy(
        update={
            "tushare_token": "official",
            "tushare_proxy_token": "proxy",
            "tushare_proxy_url": "https://example.invalid",
            "provider_policy_overrides": {"market": "efinance_market,efinance_market,akshare_market"},
        }
    )
    registry = VendorProviderRegistry(settings)
    with patch("research_system.adapters.vendors.provider_registry.find_spec", return_value=object()):
        assert [p.provider_id for p in registry.get_provider_chain(" MARKET ", "CN_EQUITY")] == [
            "tushare_proxy_market",
            "tushare_market",
            "efinance_market",
            "akshare_market",
        ]
        settings.provider_policy_overrides["market"] = "direct_http_market"
        assert [p.provider_id for p in registry.get_provider_chain("market", "cn")] == [
            "tushare_proxy_market",
            "tushare_market",
            "direct_http_market",
        ]
    with patch("research_system.adapters.vendors.provider_registry.find_spec", return_value=None):
        assert [p.provider_id for p in registry.get_provider_chain("market", "cn")] == [
            "tushare_proxy_market",
            "direct_http_market",
        ]
        assert registry.get_provider_chain("unknown", "cn_equity") == []
