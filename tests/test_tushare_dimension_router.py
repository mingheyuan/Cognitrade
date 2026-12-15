from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.runtime.platform.settings import Settings


class _Frame:
    def __init__(self, rows):
        self.rows = rows
        self.empty = not rows

    def to_dict(self, *_args):
        return self.rows


class DimensionClientStub:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def query(self, api, **params):
        self.calls.append((api, params))
        response = self.responses.get(api, [])
        if isinstance(response, Exception):
            raise response
        return _Frame(response(params) if callable(response) else response)


class TuShareDimensionRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.settings = Settings.from_env(Path(self.temp_dir.name)).model_copy(update={
            "tushare_token": "official-private", "tushare_proxy_token": "proxy-private",
            "tushare_proxy_url": "https://proxy.example.test", "tushare_request_timeout_seconds": 2,
        })

    def collect(self, dimension, **kwargs):
        return router.collect_preferred_dimension(dimension, "002371.SZ", settings=self.settings,
                                                  as_of_date=date(2026, 9, 24), **kwargs)

    def test_partial_proxy_then_official_fill_preserves_values_and_sources(self):
        proxy = DimensionClientStub({})
        official = DimensionClientStub({})
        proxy.payload = {"price": 0, "enabled": False, "nested": {"proxy": 1}, "rows": [{"primary": 1}]}
        official.payload = {"price": 99, "enabled": True, "nested": {"proxy": 2, "official": 3}, "rows": [{"secondary": 2}]}
        with patch.object(router, "create_tushare_client", side_effect=[proxy, official]) as factory, patch.object(
            router, "_basic", side_effect=lambda q, *_args: q.client.payload,
        ):
            result = self.collect("0_basic")
        self.assertEqual([call.kwargs["source_id"] for call in factory.call_args_list], ["tushare_proxy", "tushare"])
        self.assertEqual(result["data"]["price"], 0)
        self.assertIs(result["data"]["enabled"], False)
        self.assertEqual(result["data"]["nested"], {"proxy": 1, "official": 3})
        self.assertEqual(result["data"]["rows"], [{"primary": 1}])
        self.assertEqual(result["field_sources"]["nested.official"], "tushare_market")
        self.assertEqual(result["field_sources"]["price"], "tushare_proxy_market")
        self.assertEqual(result["_pipeline"]["quality"], "partial")
        self.assertNotIn("private", repr(result))

    def test_failure_falls_back_without_credential_or_error_leak(self):
        client = DimensionClientStub({"daily_basic": [{"trade_date": "20260924", "close": 10}]})
        with patch.object(router, "create_tushare_client", side_effect=[PermissionError("proxy-private"), client]):
            result = self.collect("0_basic")
        self.assertEqual(result["_source"]["source_id"], "tushare")
        self.assertEqual(result["_source_trace"][0]["status"], "provider_unavailable")
        self.assertNotIn("proxy-private", repr(result))

    def test_material_summary_retains_derived_lineage_through_snapshot_and_telemetry(self):
        from research_system.schemas.snapshots import VerifiedSnapshot
        from research_system.market_data.uzi_adapter import UziSnapshotAdapter
        from research_system.runtime import event_store as otel
        from domain_packs.finance_ashare.native_sources import merge_native_missing

        proxy = DimensionClientStub({"fut_daily": [
            {"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
            {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 110},
        ]})
        official = DimensionClientStub({"fut_daily": [
            {"ts_code": "CU.SHF", "trade_date": "20260923", "close": 100},
            {"ts_code": "CU.SHF", "trade_date": "20260924", "close": 199},
        ]})
        dependencies = {"0_basic": {"data": {"industry": "半导体"},
            "_pit_context": {"safe": True, "requested_as_of_date": "2026-09-24"}}}
        with patch.object(router, "create_tushare_client", side_effect=[proxy, official]):
            result = self.collect("8_materials", dependencies=dependencies)
        result = merge_native_missing(result, {"data": {"price_trend": "错误后备值", "cost_share": "20%"},
                                               "source": "native"})
        source = result["field_sources"]["price_trend"]
        self.assertEqual(source["provider"], "tushare_proxy_materials")
        self.assertEqual(source["origin"], "derived")
        self.assertEqual(source["source_interface"], "fut_daily")
        self.assertEqual(source["source_fields"], ["materials_detail[].trend_pct_12m"])
        self.assertIn("+10.0%", result["data"]["price_trend"])
        self.assertEqual(result["field_sources"]["prices"], "tushare_proxy_materials")
        snapshot = VerifiedSnapshot(
            snapshot_type="materials", symbol="002371.SZ", query="test", snapshot_date="2026-09-24",
            facts={"_uzi_raw_result": result, **result["data"]},
            source={"skill": "materials", "vendor": "tushare_proxy", "provider_id": "tushare_proxy_materials"},
            field_sources=result["field_sources"],
        ).model_dump(mode="json")
        projected = UziSnapshotAdapter._field_source_projection(
            snapshot=snapshot, facts=snapshot["facts"], raw=result["data"], provider_id="tushare_proxy_materials",
        )
        self.assertEqual(projected["raw.price_trend"], source)
        observed = []
        with patch.object(otel, "telemetry_enabled", return_value=True), patch.object(
            otel, "telemetry_event", side_effect=lambda name, **kwargs: observed.append((name, kwargs)),
        ):
            otel.observe_data_fields(payload={"raw": result["data"]}, field_sources=projected,
                attributes={"dimension": "8_materials", "origin": "provider"})
        fields = {kwargs["attributes"]["field_path"]: kwargs["attributes"]
                  for name, kwargs in observed if name == "data.field"}
        self.assertEqual(fields["raw.price_trend"]["origin_type"], "derived")
        self.assertEqual(fields["raw.price_trend"]["provider"], "tushare_proxy_materials")

    def test_unconfigured_and_unsupported_do_not_make_network_requests(self):
        trace = []
        with patch.object(router, "create_tushare_client") as factory:
            result = router.collect_preferred_dimension("0_basic", "002371.SZ", trace=trace,
                settings=self.settings.model_copy(update={"tushare_token": None, "tushare_proxy_token": None}))
            self.assertIsNone(result)
            self.assertEqual(trace, [])
            result = self.collect("19_contests", trace=trace)
            self.assertIsNone(result)
            self.assertEqual([row["status"] for row in trace], ["not_supported", "not_supported"])
            self.assertEqual([row["reason"] for row in trace], ["no_equivalent_api", "no_equivalent_api"])
            factory.assert_not_called()

    def test_growth_preserves_source_priority_and_derived_telemetry(self):
        from research_system.market_data.uzi_adapter import UziSnapshotAdapter
        from research_system.runtime import event_store as otel

        proxy = DimensionClientStub({"npr": [{"pubtime": "2026-09-20", "title": "PMI需求材料",
            "url": "https://www.stats.gov.cn/test", "content_html": "PMI需求回暖、稳定、利好。"}]})
        official = DimensionClientStub({"npr": [{"pubtime": "2026-09-20", "title": "社融材料",
            "url": "https://www.pbc.gov.cn/test", "content_html": "社融需求下行、衰退、利空。"}]})
        dependencies = {"0_basic": {"data": {"industry": "半导体"},
            "_pit_context": {"safe": True, "requested_as_of_date": "2026-09-24"}}}
        with patch.object(router, "create_tushare_client", side_effect=[proxy, official]):
            result = self.collect("3_macro", dependencies=dependencies)
        self.assertEqual(result["data"]["growth_momentum"], "利好")
        source = result["field_sources"]["growth_momentum"]
        self.assertEqual(source["provider"], "tushare_proxy_macro")
        self.assertEqual(source["origin"], "derived")
        self.assertEqual(source["host_extension"], "macro-growth-keywords-v1")
        facts = {"_uzi_raw_result": result, **result["data"]}
        projected = UziSnapshotAdapter._field_source_projection(
            snapshot={"field_sources": result["field_sources"]}, facts=facts,
            raw=result["data"], provider_id="tushare_proxy_macro")
        self.assertEqual(projected["raw.growth_momentum"], source)
        observed = []
        with patch.object(otel, "telemetry_enabled", return_value=True), patch.object(
            otel, "telemetry_event", side_effect=lambda name, **kwargs: observed.append((name, kwargs)),
        ):
            otel.observe_data_fields(payload={"raw": result["data"]}, field_sources=projected,
                attributes={"dimension": "3_macro", "origin": "provider"})
        fields = {kwargs["attributes"]["field_path"]: kwargs["attributes"]
                  for name, kwargs in observed if name == "data.field"}
        self.assertEqual(fields["raw.growth_momentum"]["origin_type"], "derived")
        self.assertEqual(fields["raw.growth_momentum"]["provider"], "tushare_proxy_macro")

    def test_fund_native_alias_filters_future_announcements_and_keeps_scope_honest(self):
        client = DimensionClientStub({"fund_portfolio": [
            {"symbol": "002371.SZ", "ts_code": "000001.OF", "end_date": "20260630", "ann_date": "20260831", "mkv": 100},
            {"symbol": "002371.SZ", "ts_code": "000002.OF", "end_date": "20260630", "ann_date": "20261001", "mkv": 200},
            {"symbol": "999999.SZ", "ts_code": "000003.OF", "end_date": "20260630", "ann_date": "20260831", "mkv": 300},
        ]})
        with patch.object(router, "create_tushare_client", return_value=client):
            result = self.collect("6_fund_holders")
        data = result["data"]
        self.assertEqual(data["total_funds_holding"], 1)
        self.assertEqual(data["funds"][0]["fund_code"], "000001.OF")
        self.assertEqual(data["reporting_period"], "2026-06-30")
        self.assertNotIn("top_holders", data)
        self.assertNotIn("nav_history", data)
        self.assertNotIn("active_funds_count", data)

    def test_research_deduplicates_forecast_rows_and_excludes_future_reports(self):
        common = {"report_date": "20260918", "org_name": "Example", "report_title": "Report", "author_name": "Author", "rating": "买入"}
        current = {**common, "quarter": "2026Q4", "eps": 10, "pe": 20}
        client = DimensionClientStub({"report_rc": [current, dict(current), {**common, "quarter": "2027Q4", "eps": 11, "pe": 30},
                                          {**current, "report_date": "20261001", "eps": 999}]})
        data = router._research(router.DimensionQueries(client, date(2026, 9, 24)), "002371.SZ")
        self.assertEqual(data["report_count"], 1)
        self.assertEqual(data["rating_distribution"], {"买入": 1})
        self.assertEqual(data["consensus_eps_2026"], 10)
        self.assertEqual(data["target_price_avg"], 200)

    def test_historical_governance_uses_announced_events_not_current_pledge_totals(self):
        client = DimensionClientStub({
            "stk_holdertrade": [{"ann_date": "20260530", "change_vol": 100}],
            "pledge_detail": [{"ann_date": "20261001", "pledge_amount": 100}],
        })
        data = router.collect_governance(router.DimensionQueries(client, date(2026, 9, 24)), "002371.SZ", True)
        self.assertEqual(data["ownership_changes"][0]["change_vol"], 100)
        self.assertNotIn("pledges", data)
        self.assertNotIn("controller", data)
        self.assertNotIn("pledge_stat", [api for api, _ in client.calls])

    def test_incomplete_pagination_is_not_reported_as_complete(self):
        client = DimensionClientStub({"report_rc": [{"report_date": "20260918"}] * 1000})
        with self.assertRaisesRegex(ValueError, "pagination repeated"):
            router.DimensionQueries(client, date(2026, 9, 24)).rows("report_rc", paginate=True)

    def test_capital_flow_converts_main_moneyflow_amount_from_wan_to_yuan(self):
        client = DimensionClientStub({"moneyflow_dc": [{"trade_date": "20260924", "net_amount": 12.5}]})
        data = router.collect_capital_flow(router.DimensionQueries(client, date(2026, 9, 24)), "002371.SZ")
        self.assertEqual(data["main_fund_flow_20d"][0]["主力净流入"], 125000)
        self.assertEqual(data["money_flow"][0]["amount_unit"], "CNY")

    def test_capital_flow_fallback_derives_large_orders_not_total_net_flow(self):
        client = DimensionClientStub({"moneyflow": [{"trade_date": "20260924", "net_mf_amount": 999,
            "buy_lg_amount": 10, "buy_elg_amount": 20, "sell_lg_amount": 5, "sell_elg_amount": 6}]})
        data = router.collect_capital_flow(router.DimensionQueries(client, date(2026, 9, 24)), "002371.SZ")
        self.assertEqual(data["main_fund_flow_20d"][0]["主力净流入"], 190000)
        self.assertNotEqual(data["main_fund_flow_20d"][0]["主力净流入"], 999 * 10000)

    def test_basic_eps_uses_only_disclosed_reporting_periods(self):
        client = DimensionClientStub({"daily_basic": [{"trade_date": "20260924", "close": 10}],
            "fina_indicator": [{"end_date": "20260630", "ann_date": "20260826", "eps": 4.6},
                               {"end_date": "20260930", "ann_date": "20261031", "eps": 9}]})
        data = router._basic(router.DimensionQueries(client, date(2026, 9, 24)), "002371.SZ", True)
        self.assertEqual(data["eps"], 4.6)

    def test_historical_basic_retains_profile_fields_through_native_projection(self):
        from domain_packs.finance_ashare.tools import snapshot_collector

        client = DimensionClientStub({
            "stock_basic": [{"ts_code": "002371.SZ", "name": "CURRENT NAME",
                "fullname": "Company Full Name", "act_name": "Controller",
                "industry": "CURRENT INDUSTRY", "list_date": "20100316"}],
            "daily_basic": [{"trade_date": "20260925", "close": 999},
                            {"trade_date": "20260924", "close": 10}],
            "namechange": [{"name": "HISTORICAL NAME", "start_date": "20170101",
                            "ann_date": "20161219"}],
        })
        with patch.object(router, "create_tushare_client", return_value=client):
            result = self.collect("0_basic")
        data = snapshot_collector._point_in_time_uzi_projection(
            "market", {"_uzi_raw_result": result},
        )
        self.assertEqual(data["full_name"], "Company Full Name")
        self.assertEqual(data["actual_controller"], "Controller")
        self.assertEqual(data["name"], "HISTORICAL NAME")
        self.assertEqual(data["price"], 10)
        self.assertIsNone(data.get("industry"))
        self.assertEqual(result["field_sources"]["full_name"], "tushare_proxy_market")
        self.assertEqual(result["field_sources"]["actual_controller"], "tushare_proxy_market")


if __name__ == "__main__":
    unittest.main()
