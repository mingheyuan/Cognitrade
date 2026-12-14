from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from research_system.adapters.vendors.provider_execution import execute_provider_chain
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.data_source_registry import DataSourceRegistry
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.providers import MarketDataProviderCatalog
from research_system.runtime.platform.settings import Settings


class TuShareProviderPriorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.settings = Settings.from_env(Path(self.temp_dir.name)).model_copy(update={
            "tushare_token": "official-test-secret",
            "tushare_proxy_token": "proxy-test-secret",
            "tushare_proxy_url": "https://proxy.example.test",
            "mx_api_key": "mx-test-secret",
            "provider_policy_overrides": {},
        })
        self.dependency_patch = patch(
            "research_system.adapters.vendors.provider_registry.find_spec",
            return_value=object(),
        )
        self.dependency_patch.start()
        self.addCleanup(self.dependency_patch.stop)

    def chain(self, dim="market", **settings):
        registry = VendorProviderRegistry(self.settings.model_copy(update=settings))
        return registry.get_provider_chain(dim, "cn_equity")

    def test_every_installed_tushare_adapter_has_proxy_then_official(self) -> None:
        for dim in (contract.snapshot_type for contract in DEFAULT_DIMENSION_REGISTRY):
            with self.subTest(dim=dim):
                chain = self.chain(dim)
                self.assertEqual([provider.source_id for provider in chain[:2]], ["tushare_proxy", "tushare"])
                self.assertTrue(all(provider.source_id not in {"tushare_proxy", "tushare"} for provider in chain[2:]))
                self.assertEqual(chain[0].dims, chain[1].dims)
                self.assertNotEqual(chain[0].provider_id, chain[1].provider_id)

    def test_catalog_distinguishes_routing_from_equivalent_data_support(self) -> None:
        with patch("research_system.market_data.providers.find_spec", return_value=object()):
            catalog = MarketDataProviderCatalog(self.settings)
            for prefix in ("tushare", "tushare_proxy"):
                contests = catalog.test_configuration(f"{prefix}_contests")
                self.assertTrue(contests["configured"])
                self.assertTrue(contests["routing_candidate"])
                self.assertFalse(contests["ok"])
                self.assertFalse(contests["provides_dimension_data"])
                self.assertFalse(contests["supports_historical_reconstruction"])
                self.assertEqual(contests["status"], "no_equivalent_api")
                self.assertEqual(catalog.get(f"{prefix}_macro")["data_support"], "partial")
        sources = DataSourceRegistry()
        expected = {contract.snapshot_type for contract in DEFAULT_DIMENSION_REGISTRY} - {"contests"}
        for source_id in ("tushare", "tushare_proxy"):
            self.assertEqual(set(sources.get(source_id).dims), expected)

    def test_credentials_are_isolated_and_missing_endpoint_is_skipped(self) -> None:
        self.assertEqual(self.chain(tushare_proxy_token=None)[0].source_id, "tushare")
        self.assertEqual(self.chain(tushare_proxy_url="")[0].source_id, "tushare")
        only_proxy = self.chain(tushare_token=None)
        self.assertEqual(only_proxy[0].source_id, "tushare_proxy")
        self.assertNotIn("tushare", [provider.source_id for provider in only_proxy])
        no_keys = self.chain(tushare_token=None, tushare_proxy_token=None)
        self.assertEqual(no_keys[0].provider_id, "akshare_market")

    def test_missing_official_sdk_does_not_disable_http_proxy(self) -> None:
        with patch("research_system.adapters.vendors.provider_registry.find_spec", side_effect=lambda module: None if module == "tushare" else object()):
            chain = self.chain()
        self.assertEqual(chain[0].source_id, "tushare_proxy")
        self.assertNotIn("tushare", [provider.source_id for provider in chain])

    def test_override_selects_fallbacks_but_cannot_demote_tushare(self) -> None:
        chain = self.chain(provider_policy_overrides={
            "market": "baostock_market,akshare_market,akshare_market",
        })
        self.assertEqual([provider.provider_id for provider in chain], [
            "tushare_proxy_market", "tushare_market", "baostock_market", "akshare_market",
        ])
        reversed_chain = self.chain(provider_policy_overrides={
            "market": "akshare_market,tushare_market,tushare_proxy_market",
        })
        self.assertEqual([provider.provider_id for provider in reversed_chain], [
            "tushare_proxy_market", "tushare_market", "akshare_market",
        ])

    def test_priority_does_not_invent_unsupported_market_or_dimensions(self) -> None:
        registry = VendorProviderRegistry(self.settings)
        for dim, market in (("market", "unsupported_market"), ("nonexistent_dimension", "cn_equity")):
            self.assertFalse(any(
                provider.source_id in {"tushare_proxy", "tushare"}
                for provider in registry.get_provider_chain(dim, market)
            ))

    def test_proxy_failure_then_official_no_data_reaches_other_source(self) -> None:
        chain = self.chain(provider_policy_overrides={"market": "akshare_market"})
        calls = []

        def proxy():
            calls.append("proxy")
            raise TimeoutError("private transport detail")

        def official():
            calls.append("official")
            return {"availability": "no_data"}

        def fallback():
            calls.append("akshare")
            return {"price": 10}

        result = execute_provider_chain(providers=chain, loaders={
            "tushare_proxy_market": proxy,
            "tushare_market": official,
            "akshare_market": fallback,
        })
        self.assertEqual(calls, ["proxy", "official", "akshare"])
        self.assertEqual(result.provider.source_id, "akshare")
        self.assertEqual([entry["status"] for entry in result.trace], ["provider_unavailable", "no_data", "available"])
        self.assertNotIn("private transport detail", str(result))

    def test_proxy_success_stops_and_preserves_separate_provenance(self) -> None:
        def unexpected():
            raise AssertionError("lower priority endpoint must not be called")

        result = execute_provider_chain(providers=self.chain(), loaders={
            "tushare_proxy_market": lambda: {"price": 10},
            "tushare_market": unexpected,
            "akshare_market": unexpected,
        })
        self.assertEqual(result.provider.source_id, "tushare_proxy")
        self.assertEqual(len(result.trace), 1)
        self.assertFalse(result.fallback_applied)

    def test_catalog_does_not_use_official_token_for_proxy_or_expose_tokens(self) -> None:
        catalog = MarketDataProviderCatalog(self.settings.model_copy(update={"tushare_proxy_token": None}))
        proxy = catalog.get("tushare_proxy_market")
        official = catalog.get("tushare_market")
        self.assertFalse(proxy["credential_configured"])
        self.assertTrue(official["credential_configured"])
        self.assertEqual(proxy["priority_tier"], 0)
        self.assertEqual(official["priority_tier"], 1)
        self.assertNotIn("test-secret", repr(catalog.list()))
        self.assertEqual(catalog.test_configuration("tushare_proxy_market")["status"], "credential_missing")


if __name__ == "__main__":
    unittest.main()
