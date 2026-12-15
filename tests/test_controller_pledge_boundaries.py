"""Controller pledges must not be completed by company totals or split sources."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.adapters.tushare import router as ts_router
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.controller_pledge import derive_controller_pledge
from research_system.market_data.uzi_adapter import UziSnapshotAdapter


TICKER = "300497.SZ"
CUTOFF = date(2026, 9, 24)


def controller_data(name="包建华", pledged=25):
    return derive_controller_pledge(
        [{"ts_code": TICKER, "act_name": name}],
        [{"ts_code": TICKER, "holder_name": name, "ann_date": "20260819",
          "start_date": "20260801", "holding_amount": 100, "pledged_amount": pledged}],
        ticker=TICKER, cutoff=CUTOFF,
    )


def settings():
    return SimpleNamespace(tushare_proxy_token="test-proxy", tushare_token="test-official",
        tushare_proxy_url="https://proxy.example.test", tushare_request_timeout_seconds=2)


def snapshot(data):
    return {
        "snapshot_type": "governance", "symbol": TICKER,
        "retrieved_at": "2026-10-01T10:00:00+08:00", "quality_status": "available",
        "facts": {"_uzi_raw_result": {"data": data, "source": "legacy"}},
        "source": {"provider_id": "legacy.governance"},
        "historical_reconstruction": {"safe": True, "requested_as_of_date": CUTOFF.isoformat(),
                                      "strategy": "published_archive"},
    }


class ControllerPledgeBoundariesTests(unittest.TestCase):
    def test_native_company_total_never_fills_controller_pledge(self):
        company = {"股票代码": "300497", "质押比例": 7.5, "质押笔数": 3}
        native = {"data": {"pledge": [company], "insider_trades_1y": [{"name": "张三"}]},
                  "source": "akshare"}
        with patch.object(router, "collect_preferred_dimension", return_value=None):
            result = source_priority.run_preferred_dimension(
                "11_governance", TICKER, lambda: native, settings=settings())
        self.assertNotIn("pledge", result["data"])
        self.assertEqual(result["data"]["company_pledge_statistics"], [company])
        self.assertEqual(result["data"]["insider_trades_1y"], [{"name": "张三"}])
        self.assertEqual(native["data"]["pledge"], [company])

    def test_preferred_controller_value_survives_native_company_total(self):
        preferred = {"data": controller_data(), "source": "tushare_proxy",
                     "_pipeline": {"quality": "partial"}}
        original = deepcopy(preferred)
        fallback = {"data": {"pledge": [{"质押比例": 99}],
                             "actual_controller": "另一家公司", "insider_trades_1y": [{"name": "张三"}]}}
        with patch.object(router, "collect_preferred_dimension", return_value=preferred):
            result = source_priority.run_preferred_dimension(
                "11_governance", TICKER, lambda: fallback, settings=settings(), as_of_date=CUTOFF)
        self.assertEqual(result["data"]["pledge"], original["data"]["pledge"])
        self.assertEqual(result["data"]["actual_controller"], "包建华")
        self.assertEqual(result["data"]["controller_pledge_coverage"]["status"], "available")
        self.assertEqual(result["data"]["company_pledge_statistics"], [{"质押比例": 99}])

    def test_proxy_missing_official_matching_then_native_order_in_both_modes(self):
        for as_of_date in (None, CUTOFF):
            calls = []

            class Frame:
                def __init__(self, rows): self.rows, self.empty = rows, not rows
                def to_dict(self, *_): return self.rows

            class Client:
                def __init__(self, source): self.source = source
                def query(self, api, **params):
                    calls.append((self.source, api))
                    if api == "stock_basic":
                        return Frame([{"ts_code": TICKER, "act_name": "包建华"}])
                    if api == "pledge_detail" and self.source == "tushare":
                        return Frame([{"ts_code": TICKER, "holder_name": "包建华",
                            "ann_date": "20260819", "start_date": "20260801",
                            "holding_amount": 100, "pledged_amount": 25}])
                    return Frame([])

            def fallback():
                calls.append(("native", "fallback"))
                return {"data": {"pledge": [{"质押比例": 99}],
                                 "insider_trades_1y": [{"name": "张三"}]}}

            with patch.object(ts_router, "create_tushare_client",
                              side_effect=lambda *_, **kw: Client(kw["source_id"])), patch(
                "research_system.adapters.vendors.chairman_disclosures.get_catalog",
                side_effect=TimeoutError("disclosure network isolated in pledge unit test"),
            ):
                result = source_priority.run_preferred_dimension(
                    "11_governance", TICKER, fallback, settings=settings(), as_of_date=as_of_date)
            sources = [source for source, _ in calls]
            self.assertLess(max(i for i, source in enumerate(sources) if source == "tushare_proxy"),
                            sources.index("tushare"))
            self.assertEqual(sources[-1], "native")
            # Only the higher source lacking personal detail needs the
            # independent no-outstanding check; official's personal ratio
            # remains authoritative and needs no company-total substitution.
            self.assertEqual([source for source, api in calls if api == "pledge_stat"],
                             ["tushare_proxy"])
            self.assertEqual(result["data"]["pledge"][0]["pledge_ratio"], 25)
            self.assertEqual(result["field_sources"]["pledge"]["provider"], "tushare_governance")

    def test_archive_adapter_rejects_legacy_company_and_raw_detail_aliases(self):
        for old in ({"pledge": [{"质押比例": 9}]},
                    {"pledges": [{"holder_name": "包建华", "holding_amount": 100, "pledged_amount": 25}]}):
            original = snapshot(old)
            result = UziSnapshotAdapter().adapt(original, symbol=TICKER, market="cn_equity",
                                               exchange_timezone="Asia/Shanghai", as_of_date=CUTOFF)
            self.assertEqual(result.payload["pledges"], [])
            self.assertNotIn("pledge", result.payload["raw"])
            self.assertNotIn("pledges", result.payload["raw"])
            self.assertEqual(result.payload["_uzi_raw_result"], original["facts"]["_uzi_raw_result"])
            self.assertIn("pledge", result.query_manifest["native_field_contract"]["data_gaps"])

    def test_archive_adapter_accepts_verified_recovery_over_legacy_envelope(self):
        original = snapshot({"pledge": [{"质押比例": 9}], "actual_controller": "另一家公司"})
        original["facts"].update(controller_data())
        result = UziSnapshotAdapter().adapt(original, symbol=TICKER, market="cn_equity",
                                           exchange_timezone="Asia/Shanghai", as_of_date=CUTOFF)
        self.assertEqual(result.payload["pledges"][0]["pledge_ratio"], 25)
        self.assertEqual(result.payload["raw"]["actual_controller"], "包建华")
        self.assertEqual(result.payload["raw"]["controller_pledge_coverage"]["status"], "available")
        self.assertEqual(result.payload["raw"]["company_pledge_statistics"], [{"质押比例": 9}])

    def test_recovery_quality_contract_rejects_company_total(self):
        from domain_packs.finance_ashare.tools.snapshots.quality import (
            apply_dimension_quality_contract,
        )

        original = snapshot({"pledge": [{"质押比例": 9}]})
        original["facts"]["pledge"] = [{"pledge_count": 1, "pledge_ratio": 9}]
        original["facts"]["insider_trades_1y"] = [{"name": "张三"}]
        result = apply_dimension_quality_contract(original)
        self.assertNotIn("pledge", result["facts"])
        self.assertNotIn("pledge", result["facts"]["_uzi_raw_result"]["data"])
        self.assertIn("pledge", result["missing_fields"])
        self.assertEqual(result["facts"]["insider_trades_1y"], [{"name": "张三"}])

    def test_recovery_replaces_missing_controller_observation_as_one_group(self):
        from domain_packs.finance_ashare.tools import snapshot_collector as collector

        original = snapshot({})
        original["facts"].update(derive_controller_pledge(
            [{"ts_code": TICKER, "act_name": "原实控人"}], [], ticker=TICKER, cutoff=CUTOFF))
        recovery = {"facts": controller_data(), "source": {"provider_id": "official"}}
        with patch.object(collector, "GovernanceSnapshotSkill") as skill, patch.object(
            collector, "_run_recovery_with_deadline", side_effect=lambda loader: (loader(), None)
        ):
            skill.return_value.run.return_value = recovery
            result = collector._recover_governance_snapshot(
                snapshot=original, query="治理", symbol=TICKER, provider_registry=object())
        self.assertEqual(result["facts"]["actual_controller"], "包建华")
        self.assertEqual(result["facts"]["pledge"][0]["pledge_ratio"], 25)
        self.assertEqual(result["facts"]["controller_pledge_coverage"],
                         recovery["facts"]["controller_pledge_coverage"])
        self.assertEqual(original["facts"]["actual_controller"], "原实控人")
        self.assertEqual(original["facts"]["controller_pledge_coverage"]["status"], "missing")

    def test_recovery_cannot_override_an_existing_verified_controller(self):
        from domain_packs.finance_ashare.tools import snapshot_collector as collector

        original = snapshot({})
        original["facts"].update(controller_data())
        recovery = {"facts": controller_data("另一位实控人", 80), "source": {"provider_id": "native"}}
        with patch.object(collector, "GovernanceSnapshotSkill") as skill, patch.object(
            collector, "_run_recovery_with_deadline", side_effect=lambda loader: (loader(), None)
        ):
            skill.return_value.run.return_value = recovery
            result = collector._recover_governance_snapshot(
                snapshot=original, query="治理", symbol=TICKER, provider_registry=object())
        for field in ("actual_controller", "controller", "pledge", "controller_pledge_coverage"):
            self.assertEqual(result["facts"][field], original["facts"][field])


if __name__ == "__main__":
    unittest.main()
