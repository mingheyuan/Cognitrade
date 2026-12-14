from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd

from research_system.adapters.vendors.tushare_fundamental_adapter import TuShareFundamentalAdapter
from research_system.adapters.vendors.tushare_market_adapter import TuShareMarketAdapter


class TushareAdapterTests(unittest.TestCase):
    cutoff = date(2026, 9, 24)

    def test_market_symbol_preserves_explicit_exchange_and_new_beijing_codes(self):
        self.assertEqual(TuShareMarketAdapter._ts_code("920001"), "920001.BJ")
        self.assertEqual(TuShareMarketAdapter._ts_code("920001.BJ"), "920001.BJ")
        self.assertEqual(TuShareMarketAdapter._ts_code("900001.SH"), "900001.SH")

    def test_daily_amount_is_converted_from_thousand_yuan_once(self):
        client = self.market_client()
        client.daily.return_value = pd.DataFrame([
            {"trade_date": "20260924", "close": 100, "vol": 10, "amount": 125.5},
            {"trade_date": "20260923", "close": 99, "vol": 0, "amount": 0},
            {"trade_date": "20260922", "close": 98, "vol": 5, "amount": None},
        ])
        with patch("research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client):
            adapter = TuShareMarketAdapter("test-only")
            snapshot = adapter.get_market_snapshot(symbol="002371", start_date="20260922", end_date="20260924")
            overview = adapter.get_market_overview(symbol="002371", latest_bar=snapshot["latest_bar"], as_of_date=self.cutoff)
        self.assertEqual([bar["amount"] for bar in snapshot["bars"]], [None, 0, 125500])
        self.assertEqual(snapshot["latest_bar"]["amount"], 125500)
        self.assertEqual(overview["amount"], 125500)
        self.assertEqual(snapshot["latest_bar"]["close"], 100)
        self.assertEqual(snapshot["latest_bar"]["volume"], 10)

    def test_qfq_uses_cutoff_anchor_and_adjusts_every_price_with_unordered_rows(self):
        client = MagicMock()
        client.daily.return_value = pd.DataFrame([
            {"trade_date": "20260923", "open": 200, "high": 220, "low": 180, "close": 210,
             "pre_close": 200, "vol": 10, "amount": 2},
            {"trade_date": "20260925", "open": 999, "high": 999, "low": 999, "close": 999,
             "pre_close": 999, "vol": 20, "amount": 3},
            {"trade_date": "20260924", "open": 110, "high": 120, "low": 100, "close": 115,
             "pre_close": 105, "vol": 30, "amount": 4},
        ])
        client.adj_factor.return_value = pd.DataFrame([
            {"trade_date": "20260925", "adj_factor": 10},
            {"trade_date": "20260924", "adj_factor": 2},
            {"trade_date": "20260923", "adj_factor": 1},
        ])
        with patch("research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client):
            result = TuShareMarketAdapter("test-only").get_market_snapshot(
                symbol="002371.SZ", start_date="20260923", end_date="20260924", adjust="qfq")
        self.assertEqual(result["bar_count"], 2)
        previous, latest = result["bars"]
        self.assertEqual([previous[key] for key in ("open", "high", "low", "close", "pre_close")],
                         [100, 110, 90, 105, 100])
        self.assertEqual(previous["volume"], 10)
        self.assertEqual(previous["amount"], 2000)
        self.assertEqual(latest["close"], 115)
        self.assertEqual(result["price_adjustment"]["anchor_date"], "2026-09-24")
        self.assertEqual(result["price_adjustment"]["anchor_factor"], 2)
        client.adj_factor.assert_called_once_with(ts_code="002371.SZ", start_date="20260923", end_date="20260924")

    def test_qfq_rejects_missing_invalid_and_duplicate_factors_instead_of_raw_success(self):
        client = MagicMock()
        client.daily.return_value = pd.DataFrame([
            {"trade_date": "20260923", "close": 200}, {"trade_date": "20260924", "close": 100},
        ])
        cases = [[], [{"trade_date": "20260924", "adj_factor": 2}]]
        cases += [[{"trade_date": "20260923", "adj_factor": factor}, {"trade_date": "20260924", "adj_factor": 2}]
                  for factor in (0, -1, None, float("nan"), float("inf"), True)]
        cases += [[{"trade_date": "20260923", "adj_factor": 1}, {"trade_date": "20260923", "adj_factor": 1},
                   {"trade_date": "20260924", "adj_factor": 2}]]
        for rows in cases:
            with self.subTest(rows=rows), patch(
                "research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client
            ):
                client.adj_factor.return_value = pd.DataFrame(rows)
                with self.assertRaises(ValueError):
                    TuShareMarketAdapter("test-only").get_market_snapshot(
                        symbol="002371.SZ", start_date="20260923", end_date="20260924", adjust="qfq")

    def financial_client(self):
        client = MagicMock()
        client.stock_basic.return_value = pd.DataFrame([{"ts_code": "002371.SZ", "name": "CURRENT ONLY", "industry": "CURRENT ONLY", "list_date": "20100316"}])
        client.daily_basic.return_value = pd.DataFrame([{"trade_date": "20260924", "pb": 2.0}])
        income, indicator, balances, cash = [], [], [], []
        for year in range(2020, 2026):
            common = {"ts_code": "002371.SZ", "end_date": f"{year}1231", "ann_date": f"{year + 1}0331", "report_type": "1"}
            income.append({**common, "revenue": 5e8, "n_income_attr_p": 1e8})
            cash.append({**common, "n_cashflow_act": 2e8})
            balances.append({**common, "money_cap": 5e8, "total_liab": 10e8, "total_hldr_eqy_exc_min_int": 8e8})
            indicator.append({**common, "roe_waa": 16.0, "npta": 6.9, "roic": 11.5, "netprofit_margin": 13.7, "grossprofit_margin": 39.0, "or_yoy": 20.0, "current_ratio": 2.0, "debt_to_assets": 40.0})
        half = {"ts_code": "002371.SZ", "end_date": "20260630", "ann_date": "20260826", "report_type": "1"}
        income += [{**half, "revenue": 4e8, "n_income_attr_p": 3e8}, {**half, "ann_date": "20260901", "f_ann_date": "20261001", "n_income_attr_p": 999e8}, {**half, "ann_date": "20260902", "report_type": "6", "n_income_attr_p": 777e8}]
        cash.append({**half, "n_cashflow_act": 1.5e8})
        balances.append({**half, "money_cap": 6e8, "total_liab": 11e8, "total_hldr_eqy_exc_min_int": 9e8})
        indicator.append({**half, "roe_waa": 8.0, "npta": 3.0, "roic": 5.0, "netprofit_margin": 14.0, "grossprofit_margin": 40.0, "or_yoy": 24.9, "current_ratio": 2.2, "debt_to_assets": 41.0})
        client.income.return_value = pd.DataFrame(income)
        client.fina_indicator.return_value = pd.DataFrame(indicator)
        client.balancesheet.return_value = pd.DataFrame(balances)
        client.cashflow.return_value = pd.DataFrame(cash)
        return client

    def test_financial_history_units_and_same_period_cash_ratio(self):
        client = self.financial_client()
        with patch("research_system.adapters.vendors.tushare_fundamental_adapter.create_tushare_client", return_value=client) as factory:
            result = TuShareFundamentalAdapter("proxy-only", endpoint="https://provider.example", timeout=4, source_id="tushare_proxy").get_fundamental_snapshot(symbol="002371", as_of_date=self.cutoff)
        factory.assert_called_once_with("proxy-only", endpoint="https://provider.example", timeout=4, source_id="tushare_proxy")
        native = result["financial_data"]
        self.assertEqual(native["financial_years"], [str(year) for year in range(2020, 2026)])
        self.assertEqual(native["revenue_history"], [5.0] * 6)
        self.assertEqual(native["net_profit_history"], [1.0] * 6)
        self.assertEqual(native["roe_history"], [16.0] * 6)
        self.assertEqual(native["roe"], "16.0%")
        self.assertEqual(native["gross_margin"], "40.0%")
        self.assertEqual(native["ocf_to_net_income_ratio"], 0.5)
        self.assertEqual(native["ocf_to_net_income_period"], "20260630")
        self.assertEqual(native["financial_health"]["roic"], 6.9)
        self.assertEqual(native["financial_health"]["cash"], 6.0)
        self.assertEqual(native["periods"][0]["revenue"], 5e8)
        self.assertEqual(result["financial_abstract_history"][0]["revenue"], "500000000.0元")
        self.assertEqual(result["financial_statements"]["income"][0]["n_income_attr_p"], 3e8)
        self.assertNotIn("name", result["info"])
        self.assertNotIn("industry", result["info"])
        self.assertEqual(client.income.call_args.kwargs["end_date"], "20260924")
        self.assertGreaterEqual(client.income.call_args.kwargs["limit"], 6 * 4)

    def test_publication_dates_required_and_future_revisions_excluded(self):
        rows = [
            {"end_date": "20251231", "ann_date": "20260301", "revenue": 1},
            {"end_date": "20251231", "ann_date": "20260301", "f_ann_date": "20261001", "revenue": 2},
            {"end_date": "20260630", "revenue": 3},
            {"end_date": "20260930", "ann_date": "20260901", "revenue": 4},
        ]
        visible = TuShareFundamentalAdapter._visible_rows(rows, self.cutoff)
        self.assertEqual([row["revenue"] for row in visible], [1])

    def test_metadata_and_market_valuation_do_not_fake_financial_availability(self):
        client = self.financial_client()
        for name in ("fina_indicator", "income", "balancesheet", "cashflow"):
            getattr(client, name).return_value = pd.DataFrame([{"ts_code": "002371.SZ", "ann_date": "20260826", "end_date": "20260630"}])
        with patch("research_system.adapters.vendors.tushare_fundamental_adapter.create_tushare_client", return_value=client):
            with self.assertRaisesRegex(ValueError, "no fundamental data"):
                TuShareFundamentalAdapter("test-only").get_fundamental_snapshot(symbol="002371", as_of_date=self.cutoff)

    def test_optional_interface_failure_retains_real_financial_data(self):
        client = self.financial_client()
        client.stock_basic.side_effect = TimeoutError("test timeout")
        client.balancesheet.side_effect = PermissionError("test denied")
        with patch("research_system.adapters.vendors.tushare_fundamental_adapter.create_tushare_client", return_value=client):
            result = TuShareFundamentalAdapter("test-only").get_fundamental_snapshot(symbol="002371", as_of_date=self.cutoff)
        self.assertEqual(result["unavailable_interfaces"], ["basic", "balance"])
        self.assertNotIn("cash", result["financial_health"])
        self.assertEqual(len(result["financial_data"]["periods"]), 6)

    def market_client(self):
        client = MagicMock()
        client.stock_basic.return_value = pd.DataFrame([{"ts_code": "002371.SZ", "name": "FUTURE NAME", "industry": "FUTURE INDUSTRY", "fullname": "FUTURE FULLNAME", "act_name": "FUTURE OWNER", "list_date": "20100316"}])
        client.daily_basic.return_value = pd.DataFrame([{"trade_date": "20260925", "close": 999}, {"trade_date": "20260924", "close": 100, "total_mv": 400, "circ_mv": 300, "total_share": 4, "float_share": 3, "pe_ttm": 20, "pb": 2}])
        client.fina_indicator.return_value = pd.DataFrame([{"end_date": "20260630", "ann_date": "20260826", "eps": 4.6}])
        client.namechange.return_value = pd.DataFrame([{"name": "VISIBLE NAME", "start_date": "20170101", "end_date": None, "ann_date": "20161219"}, {"name": "FUTURE NAME", "start_date": "20261001", "ann_date": "20260925"}])
        client.index_member_all.return_value = pd.DataFrame([{"ts_code": "002371.SZ", "l3_code": "850818.SI", "l3_name": "半导体设备", "in_date": "20210730", "out_date": None}])
        return client

    def test_market_overview_retains_profile_fields_and_historical_market_values(self):
        client = self.market_client()
        with patch("research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client):
            result = TuShareMarketAdapter("test-only").get_market_overview(symbol="002371", as_of_date=self.cutoff)
        self.assertEqual(result["security_name"], "VISIBLE NAME")
        self.assertEqual(result["latest_price"], 100)
        self.assertEqual(result["industry"], "半导体设备")
        self.assertEqual(result["market_cap"], 4000000)
        self.assertEqual(result["total_shares"], 40000)
        self.assertEqual(result["eps"], 4.6)
        self.assertEqual(result["actual_controller"], "FUTURE OWNER")
        self.assertEqual(result["full_name"], "FUTURE FULLNAME")
        self.assertEqual(result["valuation_date"], "2026-09-24")

    def test_market_metadata_only_is_not_success(self):
        client = self.market_client()
        client.daily_basic.return_value = pd.DataFrame()
        with patch("research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client):
            with self.assertRaisesRegex(ValueError, "no market data"):
                TuShareMarketAdapter("test-only").get_market_overview(symbol="002371", as_of_date=self.cutoff)

    def test_missing_historical_name_does_not_fall_back_to_current_name(self):
        client = self.market_client()
        client.namechange.side_effect = PermissionError("test-only")
        client.index_member_all.side_effect = PermissionError("test-only")
        with patch("research_system.adapters.vendors.tushare_market_adapter.create_tushare_client", return_value=client):
            result = TuShareMarketAdapter("test-only").get_market_overview(symbol="002371", as_of_date=self.cutoff)
        self.assertIsNone(result["security_name"])
        self.assertIsNone(result["industry"])


if __name__ == "__main__":
    unittest.main()
