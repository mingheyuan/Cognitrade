from datetime import date
import unittest
from unittest.mock import patch

from research_system.adapters.vendors.tushare_commodity_adapter import (
    summarize_material_trends, collect_commodity_dimension, collect_trap_inputs,
)


class Queries:
    target = date(2026, 9, 24)

    def __init__(self, rows):
        self.responses, self.calls = rows, []

    def rows(self, name, **params):
        self.calls.append((name, params))
        return self.responses.get(name, [])


class CommodityPriorityTests(unittest.TestCase):
    dependencies = {"0_basic": {"data": {"industry": "半导体"}, "_pit_context": {
        "safe": True, "requested_as_of_date": "2026-09-24"}}}

    def test_commodity_prices_keep_contract_and_cutoff_and_do_not_invent_cost_share(self):
        q = Queries({"fut_daily": [
            {"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
            {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110},
            {"ts_code": "CU.SHF", "trade_date": "20260925", "close": 999},
            {"ts_code": "AU.SHF", "trade_date": "20260924", "close": 200},
        ]})
        data = collect_commodity_dimension("8_materials", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(data["materials_detail"][0]["latest_price"], 110)
        self.assertEqual(data["materials_detail"][0]["code"], "CU0")
        self.assertEqual(data["materials_detail"][0]["ts_code"], "CU.SHF")
        self.assertEqual(data["exposure"]["origin_type"], "derived")
        self.assertNotIn("cost_share", data)
        self.assertNotIn(999, [row["price"] for row in data["prices"]])
        self.assertEqual(data["price_history_dates_12m"], ["2026-09-23", "2026-09-24"])
        self.assertEqual(len(data["price_history_12m"]), len(data["price_history_dates_12m"]))

    def test_futures_reuses_existing_material_contract(self):
        q = Queries({"fut_daily": [{"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}],
                     "fut_mapping": [{"ts_code": "CU.SHF", "trade_date": "20260924", "mapping_ts_code": "CU2610.SHF"}]})
        deps = {**self.dependencies, "8_materials": {"data": {"materials_detail": [{"name": "铜", "code": "CU0"}]}}}
        data = collect_commodity_dimension("9_futures", q, "002371.SZ", deps, True)
        self.assertEqual(data["contract_mapping"]["daily_mapping"][0]["mapping_ts_code"], "CU2610.SHF")
        self.assertEqual(data["price_history_60d"], [110])

    def test_material_trend_averages_actual_changes_and_declares_real_windows(self):
        q = Queries({"fut_daily": [
            {"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
            {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110},
            {"ts_code": "CU.SHF", "trade_date": "20260925", "close": 999},
            {"ts_code": "AU.SHF", "trade_date": "20260922", "close": 100},
            {"ts_code": "AU.SHF", "trade_date": "20260924", "close": 80},
        ]})
        data = collect_commodity_dimension("8_materials", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(data["price_trend"], "区间均 -5.0%（2026-09-22至2026-09-24）")
        summary = data["price_trend_details"]
        self.assertAlmostEqual(summary["value_pct"], -5)
        self.assertEqual(summary["basis"], "each_material_observed_window")
        self.assertEqual({row["start"] for row in summary["observations"]}, {"2026-09-22", "2026-09-23"})
        self.assertTrue(all(row["end"] == "2026-09-24" for row in summary["observations"]))

    def test_material_trend_requires_observed_interval_and_keeps_valid_zero(self):
        base = {"name": "铜", "ts_code": "CU.SHF", "trend_pct_12m": 0,
                "price_history_dates_12m": ["2026-09-23", "2026-09-24"]}
        self.assertEqual(summarize_material_trends([base])["price_trend_details"]["value_pct"], 0)
        for row in ({**base, "trend_pct_12m": None}, {**base, "trend_pct_12m": float("nan")},
                    {**base, "price_history_dates_12m": ["2026-09-24"]}):
            self.assertEqual(summarize_material_trends([row]), {})
        q = Queries({"fut_daily": [{"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110}]})
        data = collect_commodity_dimension("8_materials", q, "002371.SZ", self.dependencies, True)
        self.assertNotIn("price_trend", data)

    def test_futures_contract_alias_uses_same_cutoff_bounded_computed_trend(self):
        q = Queries({"fut_daily": [
            {"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
            {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110},
            {"ts_code": "CU.SHF", "trade_date": "20260925", "close": 999},
        ]})
        data = collect_commodity_dimension("9_futures", q, "002371.SZ", self.dependencies, True)
        self.assertEqual(data["price_trend"], "区间 +10.0%")
        self.assertEqual(data["price_trend"], data["contract_trend"])
        self.assertEqual(data["latest_record_date"], "2026-09-24")
        self.assertNotIn("inventory", data)

    def test_historical_mapping_does_not_use_current_or_wrong_cutoff_dependencies(self):
        dependencies = {"0_basic": {"data": {"industry": "钢铁"}},
            "8_materials": {"data": {"materials_detail": [{"code": "RB0", "name": "螺纹钢"}]},
                "_pit_context": {"safe": True, "requested_as_of_date": "2026-10-01"}}}
        q = Queries({})
        self.assertEqual(collect_commodity_dimension("9_futures", q, "002371.SZ", dependencies, True), {})
        self.assertFalse(any(name == "fut_daily" for name, _ in q.calls))

    def test_no_price_does_not_create_fake_coverage_or_empty_proof(self):
        self.assertEqual(collect_commodity_dimension("8_materials", Queries({}), "002371.SZ", self.dependencies), {})

    def test_trap_price_inputs_do_not_claim_eight_signals_are_safe(self):
        q = Queries({"daily": [{"ts_code": "002371.SZ", "trade_date": "20260924", "close": 110}],
                     "fina_indicator": [{"ts_code": "002371.SZ", "end_date": "20260630", "ann_date": "20261001", "roe": 2}]})
        data = collect_trap_inputs(q, "002371.SZ")
        self.assertIn("price_history", data["supplementary_inputs"])
        self.assertNotIn("financial_indicators", data["supplementary_inputs"])
        for key in ("signals", "trap_score", "trap_level", "signals_hit_count"):
            self.assertNotIn(key, data)
