"""Exercise real pagination and date discovery before absence can mean zero."""
from datetime import date
import unittest

from research_system.adapters.vendors.controller_pledge import derive_controller_pledge
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries, collect_governance
from research_system.adapters.vendors.tushare_pledge_status import enrich_pledge_status


TICKER = "002371.SZ"
ZERO = dict(ts_code=TICKER, end_date="20260605", pledge_count=0,
            unrest_pledge=0, rest_pledge=0, pledge_ratio=0)


class Frame:
    def __init__(self, rows):
        self.rows, self.empty = rows, not rows

    def to_dict(self, *_):
        return self.rows


class Client:
    source_id = "tushare_proxy"

    def __init__(self, market_date="20260924", failure=None, repeated=False, history=None):
        self.market_date, self.failure, self.repeated = market_date, failure, repeated
        self.history = [ZERO] if history is None else history
        self.calls = []

    def query(self, api, **params):
        self.calls.append(params)
        if params.get("ts_code"):
            if self.failure == "history":
                raise TimeoutError("history unavailable")
            return Frame(self.history)
        day, offset = params["end_date"], params["offset"]
        if self.failure == (day, offset):
            raise TimeoutError("page unavailable")
        if day != self.market_date:
            return Frame([])
        start = 0 if self.repeated else offset
        return Frame([dict(ts_code=f"{600000 + i}.SH", end_date=day,
                           pledge_count=1, unrest_pledge=1, rest_pledge=0)
                      for i in range(start, min(start + 1000, 1001))])


def run(client, cutoff=date(2026, 9, 24), detail_status="success"):
    data = derive_controller_pledge([dict(ts_code=TICKER, act_name="北京电子控股有限责任公司")],
                                   [], ticker=TICKER, cutoff=cutoff)
    return enrich_pledge_status(DimensionQueries(client, cutoff), TICKER, data,
                               detail_query_status=detail_status)


class PledgeStatusAcquisitionTests(unittest.TestCase):
    def test_identity_failure_remains_explicit_query_failure_in_both_modes(self):
        class IdentityFailure:
            def query(self, api, **params):
                if api == "stock_basic":
                    raise TimeoutError("identity unavailable")
                return Frame([])
        for historical in (False, True):
            result = collect_governance(DimensionQueries(IdentityFailure(), date(2026, 9, 24)), TICKER, historical)
            self.assertNotIn("pledge", result)
            coverage = result["controller_pledge_coverage"]
            self.assertEqual(coverage["reason"], "controller_identity_query_failed")
            self.assertEqual(coverage["status_category"], "query_failed")
            self.assertIn("stock_basic", coverage["failed_queries"])

    def test_normal_and_backfill_discover_latest_complete_period(self):
        for cutoff, market_date in ((date(2026, 10, 23), "20261016"),
                                    (date(2026, 9, 24), "20260924")):
            with self.subTest(cutoff=cutoff):
                client = Client(market_date)
                result = run(client, cutoff)
                row = result["pledge"][0]
                self.assertEqual(row["pledge_ratio"], 0)
                self.assertEqual(row["last_explicit_zero_date"], "2026-06-05")
                self.assertEqual(row["statistics_date"].replace("-", ""), market_date)
                self.assertEqual(row["evidence"]["market_universe"]["row_count"], 1001)
                self.assertTrue(any(call["offset"] == 1000 for call in client.calls))

    def test_failed_second_page_never_becomes_absent_zero(self):
        result = run(Client(failure=("20260924", 1000)))
        self.assertNotIn("pledge", result)
        self.assertEqual(result["controller_pledge_coverage"]["market_query_status"], "failed")

    def test_repeated_page_never_becomes_complete_evidence(self):
        result = run(Client(repeated=True))
        self.assertNotIn("pledge", result)
        self.assertEqual(result["controller_pledge_coverage"]["market_query_status"], "failed")

    def test_failed_newer_date_is_not_skipped(self):
        client = Client("20260923", failure=("20260924", 0))
        self.assertNotIn("pledge", run(client))
        self.assertFalse(any(call.get("end_date") == "20260923" for call in client.calls))

    def test_empty_market_for_entire_window_does_not_prove_zero(self):
        client = Client("20260605")
        self.assertNotIn("pledge", run(client))
        self.assertEqual(len(client.calls), 16)

    def test_empty_or_positive_company_history_cannot_infer_zero(self):
        for history in ([], [{**ZERO, "pledge_count": 1, "unrest_pledge": 10}]):
            client = Client(history=history)
            self.assertNotIn("pledge", run(client))
            self.assertEqual(len(client.calls), 1)

    def test_detail_failure_does_not_query_or_infer_zero(self):
        client = Client()
        result = run(client, detail_status="failed")
        self.assertNotIn("pledge", result)
        self.assertEqual(client.calls, [])
        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "query_failed")

    def test_valid_controller_ratio_avoids_statistics_queries(self):
        data = derive_controller_pledge([dict(ts_code=TICKER, act_name="甲")],
            [dict(ts_code=TICKER, holder_name="甲", ann_date="20260901", start_date="20260901",
                  holding_amount=100, pledged_amount=25)], ticker=TICKER, cutoff=date(2026, 9, 24))
        client = Client()
        result = enrich_pledge_status(DimensionQueries(client, date(2026, 9, 24)), TICKER, data,
                                      detail_query_status="success")
        self.assertEqual(result["pledge"][0]["pledge_ratio"], 25)
        self.assertEqual(client.calls, [])

    def test_incomplete_positive_disclosure_does_not_query_zero_fallback(self):
        data = derive_controller_pledge([dict(ts_code=TICKER, act_name="甲")],
            [dict(ts_code=TICKER, holder_name="甲", ann_date="20260923", start_date="20260923",
                  pledged_amount=100)], ticker=TICKER, cutoff=date(2026, 9, 24))
        client = Client()
        result = enrich_pledge_status(DimensionQueries(client, date(2026, 9, 24)), TICKER, data,
                                      detail_query_status="success")
        self.assertNotIn("pledge", result)
        self.assertEqual(client.calls, [])
        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")
