from copy import deepcopy
from datetime import date
import unittest
from unittest.mock import patch

from domain_packs.finance_ashare.tools import snapshot_collector
from domain_packs.finance_ashare.tools.snapshot_collector import (
    _annotate_point_in_time_snapshot,
    _point_in_time_uzi_projection,
)
from research_system.adapters.vendors.baostock_market_adapter import BaoStockMarketAdapter
from research_system.adapters.vendors.efinance_market_adapter import EFinanceMarketAdapter
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry


class SnapshotContractMappingTests(unittest.TestCase):
    def test_market_recovery_retries_transient_primary_failures_before_baostock(self):
        registry = snapshot_collector._default_provider_registry()
        chain = [registry.get("efinance_market"), registry.get("baostock_market")]
        history = {"latest_bar": {"close": 12.5}}
        for outcomes, expected in (
            ([TimeoutError, ConnectionError, history], "efinance_market"),
            ([TimeoutError] * 3, "baostock_market"),
            ([ValueError("no data")], "baostock_market"),
        ):
            with (
                self.subTest(outcomes=outcomes),
                patch.object(VendorProviderRegistry, "get_provider_chain", return_value=chain),
                patch.object(snapshot_collector, "sleep"),
                patch.object(EFinanceMarketAdapter, "get_market_snapshot", side_effect=outcomes) as primary,
                patch.object(EFinanceMarketAdapter, "get_market_overview", return_value={"security_name": "测试"}),
                patch.object(BaoStockMarketAdapter, "get_market_snapshot", return_value=history) as fallback,
            ):
                result = snapshot_collector._recover_market_snapshot(
                    snapshot={"facts": {"_uzi_raw_result": {"_timeout": True}}},
                    query="600001", symbol="600001.SH", provider_registry=registry,
                )
                self.assertEqual(primary.call_count, len(outcomes))
                self.assertEqual(fallback.call_count, int(expected == "baostock_market"))
                self.assertEqual(result["source"]["provider_id"], expected)

    def test_market_maps_existing_visible_fields_and_keeps_native_units(self):
        facts = {"market_overview": {
            "market_cap": 473_918_588_952.0,
            "eps": 4.6486,
            "listed_date": "2010-03-16",
        }}
        before = deepcopy(facts)
        data = _point_in_time_uzi_projection("market", facts)
        self.assertEqual(data["market_cap"], "4739.19亿")
        self.assertEqual(data["market_cap_raw"], 473_918_588_952.0)
        self.assertEqual(data["eps"], 4.6486)
        self.assertEqual(data["listed_date"], "2010-03-16")
        self.assertNotIn("full_name", data)
        self.assertNotIn("actual_controller", data)
        self.assertEqual(facts, before)

    def test_absent_observations_stay_absent_and_zero_eps_is_not_missing(self):
        data = _point_in_time_uzi_projection("market", {"market_overview": {"eps": 0}})
        self.assertEqual(data["eps"], 0)
        self.assertIsNone(data["listed_date"])
        self.assertNotIn("market_cap", data)
        kline = _point_in_time_uzi_projection("kline", {"history": {"bars": []}})
        self.assertNotIn("kline_daily", kline)

    def test_projection_provenance_follows_field_provider_not_primary_provider(self):
        snapshot = {
            "symbol": "002371.SZ", "snapshot_type": "market",
            "source": {"provider_id": "tushare_proxy_market"},
            "facts": {"availability": "available", "market_overview": {
                "security_name": "北方华创", "latest_price": 653.06,
                "market_cap": 473_918_588_952.0, "eps": 4.6486,
                "listed_date": "2010-03-16",
            }},
            "field_sources": {
                "market_overview.market_cap": "tushare_proxy_market",
                "market_overview.eps": "tushare_market",
                "market_overview.listed_date": "akshare_market",
            },
        }
        before = deepcopy(snapshot)
        annotated = _annotate_point_in_time_snapshot(
            snapshot, snapshot_type="market", as_of_date=date(2026, 9, 24), cutoff_at=None,
        )
        native = annotated["facts"]["_uzi_raw_result"]
        for key, source in (("market_cap", "tushare_proxy_market"),
                            ("eps", "tushare_market"), ("listed_date", "akshare_market")):
            self.assertEqual(native["field_sources"][key], source)
            self.assertEqual(annotated["field_sources"][key], source)
        self.assertEqual(snapshot, before)

    def test_kline_alias_preserves_sequence_adjustment_and_does_not_fake_indicators(self):
        bars = [{"date": "2026-09-23", "close": 100, "amount": 1000},
                {"date": "2026-09-24", "close": 110, "amount": 1100}]
        facts = {"history": {"bars": bars, "adjust": ""}}
        before = deepcopy(facts)
        data = _point_in_time_uzi_projection("kline", facts)
        self.assertEqual(data["kline_daily"], bars)
        self.assertEqual(data["ohlcv"], bars)
        self.assertEqual(data["ohlcv_adjustment"], "none")
        for key in ("ma5", "rsi", "price_change_1m", "price_change_3m"):
            self.assertNotIn(key, data)
        self.assertEqual(facts, before)

    def test_existing_native_envelope_gets_alias_without_losing_source(self):
        bars = [{"date": "2026-09-24", "close": 110}]
        snapshot = {
            "symbol": "002371.SZ", "snapshot_type": "kline",
            "source": {"provider_id": "tushare_proxy_kline"},
            "facts": {"availability": "available", "_uzi_raw_result": {
                "data": {"ohlcv": bars, "ohlcv_adjustment": "none"},
                "_source": {"source_id": "tushare_proxy"},
                "field_sources": {"ohlcv": "tushare_proxy_kline"},
            }},
        }
        before = deepcopy(snapshot)
        annotated = _annotate_point_in_time_snapshot(
            snapshot, snapshot_type="kline", as_of_date=date(2026, 9, 24), cutoff_at=None,
        )
        native = annotated["facts"]["_uzi_raw_result"]
        self.assertEqual(native["data"]["kline_daily"], bars)
        self.assertEqual(native["field_sources"]["kline_daily"], "tushare_proxy_kline")
        self.assertEqual(native["_source"], {"source_id": "tushare_proxy"})
        self.assertEqual(snapshot, before)

    def test_preferred_market_projection_keeps_existing_native_display(self):
        data = _point_in_time_uzi_projection("market", {"_uzi_raw_result": {
            "_source": {"source_id": "tushare_proxy"},
            "data": {"market_cap": "4739.19亿", "market_cap_raw": 473_918_588_952.0},
        }})
        self.assertEqual(data["market_cap"], "4739.19亿")

    def test_existing_other_provider_native_envelope_is_not_replaced_by_projection(self):
        snapshot = {
            "symbol": "002371.SZ", "snapshot_type": "market",
            "source": {"provider_id": "native_market"},
            "facts": {"availability": "available", "market_overview": {
                "eps": 4.6486, "listed_date": "2010-03-16",
            }, "_uzi_raw_result": {"data": {
                "name": "原生名称", "price": 653.06, "market_cap_raw": 473_918_588_952.0,
            }}},
        }
        before = deepcopy(snapshot)
        result = _annotate_point_in_time_snapshot(
            snapshot, snapshot_type="market", as_of_date=date(2026, 9, 24), cutoff_at=None,
        )
        native = result["facts"]["_uzi_raw_result"]["data"]
        self.assertEqual(native["name"], "原生名称")
        self.assertEqual(native["market_cap"], "4739.19亿")
        self.assertEqual(native["eps"], 4.6486)
        self.assertEqual(snapshot, before)
