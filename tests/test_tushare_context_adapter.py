from __future__ import annotations

import unittest
from copy import deepcopy
from datetime import date

from research_system.adapters.vendors.tushare_context_adapter import collect_context_dimension


class _Queries:
    def __init__(self, responses, target=date(2026, 9, 24)):
        self.target = target
        self.responses = responses
        self.calls = []
        self.queries = []
        self.errors = []

    def rows(self, api, **params):
        self.calls.append((api, params))
        response = self.responses.get(api, [])
        return deepcopy(response(params) if callable(response) else response)


class TuShareContextAdapterTests(unittest.TestCase):
    def collect(self, dimension, responses, historical=True):
        query = _Queries(responses)
        return collect_context_dimension(dimension, query, "002371.SZ", historical=historical), query

    def test_historical_macro_queries_dated_rates_without_fabricated_release_dates(self):
        data, query = self.collect("3_macro", {"shibor": [
            {"date": "20260924", "on": 0, "3m": 1.25},
            {"date": "20260925", "on": 9},
            {"date": "20240101", "on": 9},
        ]})
        self.assertEqual([api for api, _ in query.calls], ["shibor", "index_member_all", "index_member_all", "monetary_policy", "npr"])
        self.assertEqual([row["value"] for row in data["observations"]], [0, 1.25])
        self.assertEqual(data["query_window"], {"start": "2025-09-24", "end": "2026-09-24"})
        self.assertNotIn("published_at", repr(data))
        self.assertIn("GDP", data["macro_inputs_requiring_publication_proof"])

    def test_current_macro_keeps_periods_and_current_vintage_explicit(self):
        data, query = self.collect("3_macro", {
            "cn_cpi": [{"month": "202608", "nt_yoy": 0}, {"month": "202610", "nt_yoy": 999}],
            "cn_gdp": [{"quarter": "2026Q2", "gdp": 660000, "gdp_yoy": 5.3},
                       {"quarter": "2026Q4", "gdp": 999}],
        }, historical=False)
        rows = data["observations"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["value"], 0)
        self.assertTrue(all(row["vintage"] == "current_provider_version" for row in rows))
        self.assertTrue(all("date" not in row and "published_at" not in row for row in rows))
        self.assertIn("cn_gdp", [api for api, _ in query.calls])

    def test_historical_business_segments_require_their_own_publication_evidence(self):
        data, query = self.collect("5_chain", {
            "fina_mainbz": [{"end_date": "20260630", "bz_item": "设备", "bz_sales": 100000000}],
            "income": [{"end_date": "20260630", "ann_date": "20260830"}],
        })
        self.assertEqual(data, {})
        self.assertEqual(query.errors, [])
        self.assertEqual([api for api, _ in query.calls], ["fina_mainbz", "index_member_all"])
        self.assertEqual(query.queries[-1]["status"], "historical_visibility_unproven")
        self.assertEqual(query.queries[-1]["raw_row_count"], 1)
        self.assertEqual(query.queries[-1]["retained_row_count"], 0)

    def test_disclosed_segments_keep_units_and_omit_unsupported_relationships(self):
        data, _ = self.collect("5_chain", {"fina_mainbz": [
            {"end_date": "20260630", "ann_date": "20260830", "bz_item": "设备", "bz_sales": 200000000, "curr_type": "CNY"},
            {"end_date": "20260630", "ann_date": "20261001", "bz_item": "未来", "bz_sales": 900000000},
            {"end_date": "20260630", "ann_date": "20260830", "bz_item": "合计", "bz_sales": 200000000},
        ]})
        self.assertEqual(data["main_business_breakdown"], [{"name": "设备", "value": 2}])
        self.assertEqual(data["segments"][0]["revenue"], 200000000)
        self.assertEqual(data["business_breakdown_unit"], "CNY_100million")
        self.assertNotIn("upstream", data)
        self.assertNotIn("downstream", data)
        self.assertNotIn("concentration", data)

    def test_mixed_currency_segments_are_not_summed_or_converted_without_fx(self):
        data, _ = self.collect("5_chain", {"fina_mainbz": [
            {"end_date": "20260630", "bz_item": "境内", "bz_sales": 200, "curr_type": "CNY"},
            {"end_date": "20260630", "bz_item": "境外", "bz_sales": 100, "curr_type": "USD"},
        ]}, historical=False)
        self.assertEqual(len(data["segments"]), 2)
        self.assertEqual(data["main_business_breakdown"], [])
        self.assertEqual(data["business_breakdown_unit"], "mixed_currencies_not_aggregated")

    def test_moat_uses_disclosed_expense_not_investment_or_a_fabricated_score(self):
        data, _ = self.collect("14_moat", {"income": [
            {"end_date": "20260630", "ann_date": "20260830", "f_ann_date": "20261001", "rd_exp": 999, "revenue": 1000},
            {"end_date": "20251231", "ann_date": "20260401", "rd_exp": 0, "total_revenue": 100000000, "report_type": "1"},
        ]})
        research = data["research_and_development"]
        self.assertEqual(research["period"], "2025-12-31")
        self.assertEqual(research["expense_to_revenue_pct"], 0)
        self.assertEqual(research["source_fields"], ["income.rd_exp", "income.total_revenue"])
        self.assertEqual(research["metric"], "research_and_development_expense")
        self.assertNotIn("factors", data)
        self.assertNotIn("score", research)

    def test_moat_sends_a_bounded_publication_window_to_compatible_endpoint(self):
        def income(params):
            if params.get("start_date") != "20240101" or params.get("limit") != 100 or "rd_exp" not in params.get("fields", ""):
                return []
            return [{"ts_code": "002371.SZ", "end_date": "20260630", "ann_date": "20260830", "rd_exp": 100, "revenue": 1000},
                    {"ts_code": "600519.SH", "end_date": "20260630", "ann_date": "20260901", "rd_exp": 999, "revenue": 1000}]
        data, _ = self.collect("14_moat", {"income": income})
        self.assertEqual(data["research_and_development"]["expense"], 100)
        self.assertIn("10.00%", data["rd_summary"])

    def peer_responses(self):
        codes = ["002371.SZ", "000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"]
        members = [{"ts_code": code, "name": code, "l3_code": "850001.SI", "l3_name": "测试行业", "in_date": "20200101"} for code in codes]
        members += [{"ts_code": "000999.SZ", "l3_code": "850001.SI", "in_date": "20261001"},
                    {"ts_code": "000888.SZ", "l3_code": "850001.SI", "in_date": "20200101", "out_date": "20260901"}]
        quotes = [{"ts_code": code, "trade_date": "20260924", "close": 10, "pe_ttm": 10 + index, "pb": 1, "total_mv": 100 + index} for index, code in enumerate(codes)]
        quotes += [{"ts_code": "000999.SZ", "trade_date": "20260924", "total_mv": 9999},
                   {"ts_code": "000888.SZ", "trade_date": "20260924", "total_mv": 9999},
                   {"ts_code": "000001.SZ", "trade_date": "20260925", "total_mv": 99999}]
        return {
            "index_member_all": lambda params: [row for row in members if not params.get("ts_code") or row["ts_code"] == params["ts_code"]],
            "daily_basic": lambda params: [quotes[0]] if params.get("ts_code") else quotes,
        }

    def test_similar_stocks_requires_real_prices_for_native_industry_candidates(self):
        data, query = self.collect("similar_stocks", self.peer_responses())
        # The fixture only has market caps. Native _fetch_peer_basics requires
        # an observed price before emitting a static industry-map candidate.
        self.assertEqual(data["similar_stocks"], [])
        self.assertIn("pinned native", data["selection_basis"])
        self.assertIn("N", [params["is_new"] for api, params in query.calls if api == "index_member_all"])
        self.assertTrue(all(params.get("ts_code") for api, params in query.calls if api == "daily_basic"))

    def test_historical_peer_names_require_visible_namechange_not_current_member_labels(self):
        responses = self.peer_responses()
        responses["namechange"] = lambda params: [
            {"ts_code": params["ts_code"], "name": "Historical", "ann_date": "20260101", "start_date": "20260101"},
            {"ts_code": params["ts_code"], "name": "Future", "ann_date": "20261001", "start_date": "20261001"},
        ] if params["ts_code"] == "002371.SZ" else []
        data, _ = self.collect("4_peers", responses)
        assert data["self"]["name"] == "Historical"
        assert all("name" not in r for r in data["peers"])
        assert all(r["name_gap"] == "historical_name_not_proven" for r in data["peers"])

    def test_peer_financial_ratios_use_a_shared_announced_annual_period(self):
        responses = self.peer_responses()
        # The deployed compatible endpoint returns no history for an isolated
        # end_date. Require the same bounded history request as financials.
        responses["fina_indicator"] = lambda params: [] if params.get("start_date") != "20190101" or params.get("limit") != 500 else [
            {"end_date": "20241231", "ann_date": "20250401", "roe_waa": 10, "or_yoy": 5},
            *([] if params["ts_code"] == "000001.SZ" else [
                {"end_date": "20251231", "ann_date": "20260401", "roe_waa": 99, "or_yoy": 55}]),
            {"end_date": "20251231", "ann_date": "20261001", "roe_waa": 999},
        ]
        data, _ = self.collect("4_peers", responses)
        self.assertEqual(len(data["peers"]), 5)
        self.assertTrue(all(row["roe"] == 10 and row["reporting_period"] == "2024-12-31" for row in data["peer_table"]))
        roe = next(row for row in data["peer_comparison"] if row["name"] == "ROE")
        self.assertEqual(roe["peer"], 10)
        self.assertEqual(roe["sample_size"], 5)

    def test_peers_without_a_common_report_keep_the_report_period_gap(self):
        data, _ = self.collect("4_peers", self.peer_responses())
        self.assertEqual(len(data["peers"]), 5)
        for row in data["peer_table"]:
            self.assertEqual(row["observed_at"], "2026-09-24")
            self.assertNotIn("period", row)
            self.assertNotIn("reporting_period", row)
            self.assertNotIn("financial_period", row)
            self.assertNotIn("roe", row)

    def test_unknown_context_dimension_does_not_query_or_invent_data(self):
        data, query = self.collect("19_contests", {})
        self.assertEqual(data, {})
        self.assertEqual(query.calls, [])


if __name__ == "__main__":
    unittest.main()
