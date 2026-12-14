from copy import deepcopy
from datetime import date
import unittest

from research_system.adapters.vendors.controller_pledge import (
    POLICY, apply_pledge_status, derive_controller_pledge, sanitize_governance_pledge,
)


CODE = "300497.SZ"
CUTOFF = date(2026, 9, 24)
BASIC = {"ts_code": CODE, "act_name": "包建华"}
DETAIL = {
    "ts_code": CODE, "holder_name": "包建华", "ann_date": "20260819",
    "start_date": "20260817", "holding_amount": 10839.9908, "pledged_amount": 2939.7028,
}


def derive(rows=None, basic=None):
    return derive_controller_pledge(
        [BASIC] if basic is None else basic,
        [DETAIL] if rows is None else rows, ticker=CODE, cutoff=CUTOFF,
    )


NAURA = "002371.SZ"
ZERO = {"ts_code": NAURA, "end_date": "20260605", "pledge_count": 0,
        "unrest_pledge": 0, "rest_pledge": 0, "pledge_ratio": 0}
MARKET = [{"ts_code": "600519.SH", "end_date": "20260924", "pledge_count": 10,
           "unrest_pledge": 75.67, "rest_pledge": 0}]
MARKET_EVIDENCE = {"complete": True, "scope": "all_market", "source_provider": "tushare_proxy",
                   "source_endpoint": "tushare_proxy"}


def no_outstanding(**overrides):
    data = derive_controller_pledge(
        [{"ts_code": NAURA, "act_name": "北京电子控股有限责任公司"}], [], ticker=NAURA, cutoff=CUTOFF,
    )
    args = dict(ticker=NAURA, cutoff=CUTOFF, detail_query_status="success", stat_history=[ZERO],
                stat_query_status="success", market_rows=MARKET, market_date="20260924",
                market_query_status="success", market_evidence=MARKET_EVIDENCE)
    args.update(overrides)
    return apply_pledge_status(data, **args)


class ControllerPledgeTests(unittest.TestCase):
    def assert_missing(self, data):
        self.assertNotIn("pledge", data)
        self.assertFalse(data["controller_pledge_coverage"]["complete_controller_match"])

    def test_verified_fuxiang_example_and_evidence_metadata(self):
        result = derive()
        row = result["pledge"][0]
        self.assertEqual(round(row["pledge_ratio"], 2), 27.12)
        self.assertEqual(row["质押比例"], row["pledge_ratio"])
        self.assertEqual(row["scope"], "controller_personal")
        self.assertEqual(row["ts_code"], CODE)
        self.assertEqual(row["ann_date"], "2026-08-19")
        self.assertEqual(row["as_of"], "2026-08-19")
        self.assertEqual(row["target_cutoff"], "2026-09-24")
        self.assertEqual(row["amount_unit"], "万股")
        self.assertFalse(row["historical_identity_verified"])
        self.assertEqual(result["controller"], result["actual_controller"])
        self.assertEqual(result["controller_pledge_coverage"]["policy"], POLICY)
        self.assertEqual(result["_field_provenance"]["pledge"]["origin"], "derived")
        self.assertIn("stock_basic.act_name", result["_field_provenance"]["pledge"]["source_fields"])

    def test_verified_kangtai_example(self):
        result = derive_controller_pledge(
            [{"ts_code": "300601.SZ", "act_name": "杜伟民"}],
            [{"ts_code": "300601.SZ", "holder_name": "杜伟民", "ann_date": "20260521",
              "holding_amount": 28477.5143, "pledged_amount": 7865}],
            ticker="300601.SZ", cutoff=CUTOFF,
        )
        self.assertEqual(round(result["pledge"][0]["pledge_ratio"], 2), 27.62)

    def test_explicit_zero_is_valid_and_not_an_empty_field(self):
        result = derive([{**DETAIL, "pledged_amount": 0}])
        self.assertEqual(len(result["pledge"]), 1)
        self.assertEqual(result["pledge"][0]["pledge_ratio"], 0)
        self.assertEqual(sanitize_governance_pledge(result), result)

    def test_missing_details_and_missing_identity_are_not_zero(self):
        self.assert_missing(derive([]))
        self.assert_missing(derive(basic=[]))
        for value in (None, "", "无实际控制人", "无", "不适用", "无控股股东及实际控制人", float("nan")):
            with self.subTest(value=value):
                self.assert_missing(derive(basic=[{**BASIC, "act_name": value}]))

    def test_exact_normalized_names_only(self):
        result = derive([{**DETAIL, "holder_name": " 包 建 华 "}])
        self.assertEqual(result["pledge"][0]["holder_name"], "包建华")
        for value in ("包建华及一致行动人", "包建", "包建华投资有限公司", "包建华夫妇", None):
            with self.subTest(value=value):
                self.assert_missing(derive([{**DETAIL, "holder_name": value}]))

    def test_foreign_stock_rows_never_supply_identity_or_amounts(self):
        for code in ("300601.SZ", "", None):
            with self.subTest(code=code):
                self.assert_missing(derive([{**DETAIL, "ts_code": code}]))
                self.assert_missing(derive(basic=[{**BASIC, "ts_code": code}]))

    def test_invalid_or_future_dates_do_not_qualify(self):
        for key in ("ann_date", "start_date"):
            for value in ("invalid", "20260230", "20260925", "2026-09-25", True):
                with self.subTest(key=key, value=value):
                    self.assert_missing(derive([{**DETAIL, key: value}]))
        self.assert_missing(derive([{**DETAIL, "ann_date": None}]))
        self.assert_missing(derive([{**DETAIL, "ann_date": ""}]))

    def test_optional_start_date_can_be_absent(self):
        row = {key: value for key, value in DETAIL.items() if key != "start_date"}
        self.assertIn("pledge", derive([row]))

    def test_latest_visible_cumulative_value_is_used_without_sum(self):
        older = {**DETAIL, "ann_date": "20260701", "start_date": "20260630", "pledged_amount": 5000}
        future = {**DETAIL, "ann_date": "20260925", "pledged_amount": 7000}
        result = derive([older, DETAIL, future, deepcopy(DETAIL)])
        self.assertEqual(len(result["pledge"]), 1)
        self.assertEqual(result["pledge"][0]["pledged_amount"], DETAIL["pledged_amount"])

    def test_same_disclosure_events_with_identical_totals_collapse(self):
        result = derive([DETAIL, {**DETAIL, "pledge_amount": 100}, {**DETAIL, "pledge_amount": 200}])
        self.assertEqual(len(result["pledge"]), 1)
        self.assertEqual(result["pledge"][0]["pledged_amount"], DETAIL["pledged_amount"])

    def test_conflicting_latest_totals_are_a_gap_not_first_or_older(self):
        older = {**DETAIL, "ann_date": "20260701", "start_date": "20260601"}
        conflict = {**DETAIL, "pledged_amount": 4000}
        for rows in ([older, DETAIL, conflict], [older, conflict, DETAIL]):
            with self.subTest(rows=rows):
                result = derive(rows)
                self.assert_missing(result)
                self.assertEqual(result["controller_pledge_coverage"]["controller_problems"]["包建华"],
                                 "conflicting_latest_disclosure_cumulative_totals")

    def test_invalid_latest_totals_cannot_fall_back_to_old_observation(self):
        older = {**DETAIL, "ann_date": "20260701", "start_date": "20260601"}
        self.assert_missing(derive([older, {**DETAIL, "pledged_amount": None}]))
        self.assert_missing(derive([DETAIL, {**DETAIL, "holding_amount": None}]))

    def test_numeric_validation_and_no_substitution_from_single_pledge(self):
        for key in ("holding_amount", "pledged_amount"):
            for value in (None, True, False, "", "nan", float("nan"), float("inf"), -1):
                with self.subTest(key=key, value=value):
                    self.assert_missing(derive([{**DETAIL, key: value, "pledge_amount": 100,
                                                "p_total_ratio": 5}]))
        self.assert_missing(derive([{**DETAIL, "holding_amount": 0}]))
        self.assert_missing(derive([{**DETAIL, "pledged_amount": 20000}]))
        self.assertEqual(derive([{**DETAIL, "holding_amount": "100", "pledged_amount": "20"}])
                         ["pledge"][0]["pledge_ratio"], 20)

    def test_current_release_flag_does_not_rewrite_disclosed_cumulative_totals(self):
        result = derive([{**DETAIL, "is_release": "1", "release_date": "20261001"}])
        self.assertEqual(result["pledge"][0]["pledged_amount"], DETAIL["pledged_amount"])
        self.assertNotIn("is_release", result["pledge"][0])
        self.assertIn("not_current_balance", result["pledge"][0]["observation_basis"])

    def test_multiple_controller_names_require_complete_matching_without_group_ratio(self):
        profiles = [{**BASIC, "act_name": "包建华、李四"}]
        self.assert_missing(derive(basic=profiles))
        result = derive([DETAIL, {**DETAIL, "holder_name": "李四", "holding_amount": 100,
                                 "pledged_amount": 50}], basic=profiles)
        self.assertEqual(len(result["pledge"]), 2)
        self.assertEqual({row["holder_name"] for row in result["pledge"]}, {"包建华", "李四"})
        self.assertEqual(next(row["pledge_ratio"] for row in result["pledge"] if row["holder_name"] == "李四"), 50)
        self.assertEqual(sanitize_governance_pledge(result), result)

    def test_conflicting_profile_controller_identity_is_a_gap(self):
        self.assert_missing(derive(basic=[BASIC, {**BASIC, "act_name": "李四"}]))

    def test_sanitizer_separates_company_totals_and_preserves_valid_personal_record(self):
        result = derive()
        company = {"质押比例": 25, "质押笔数": 4}
        result["pledges"] = [company]
        clean = sanitize_governance_pledge(result)
        self.assertEqual(clean["pledge"], result["pledge"])
        self.assertNotIn("pledges", clean)
        self.assertEqual(clean["company_pledge_statistics"], [company])
        self.assertIn("pledges", result)  # no mutation

    def test_sanitizer_rejects_legacy_company_rows_and_raw_detail_lists(self):
        company = {"pledge_ratio": 0, "pledge_count": 0}
        clean = sanitize_governance_pledge({"pledge": [company], "pledges": [DETAIL],
                                            "_field_provenance": {"pledge": {"origin": "direct"}}})
        self.assert_missing(clean)
        self.assertEqual(clean["company_pledge_statistics"], [company])
        self.assertEqual(clean["pledge_observations"], [DETAIL])
        self.assertNotIn("pledge", clean["_field_provenance"])
        self.assertEqual(clean["controller_pledge_coverage"]["policy"], POLICY)

    def test_sanitizer_does_not_accept_only_a_scope_label_or_wrong_ratio(self):
        for key, value in (("pledge_ratio", 80), ("质押比例", 80), ("holder_name", "李四"),
                           ("scope", "company"), ("ann_date", "20260925"),
                           ("source_interface", "pledge_stat"), ("holding_amount", 0)):
            with self.subTest(key=key, value=value):
                result = derive()
                result["pledge"][0][key] = value
                self.assert_missing(sanitize_governance_pledge(result))
        self.assert_missing(sanitize_governance_pledge({"pledge": [{**DETAIL, "scope": "controller_personal"}]}))

    def test_sanitizer_rejects_partial_multicontroller_and_conflicting_merged_records(self):
        result = derive()
        result["actual_controller"] = "包建华、李四"
        self.assert_missing(sanitize_governance_pledge(result))
        result = derive()
        other = derive([{**DETAIL, "pledged_amount": 100}])
        result["pledges"] = other["pledge"]
        self.assert_missing(sanitize_governance_pledge(result))

    def test_sanitizer_is_idempotent_and_does_not_mutate_input(self):
        result = {"pledge": [{"pledge_ratio": 0}], "insider": [1]}
        before = deepcopy(result)
        clean = sanitize_governance_pledge(result)
        self.assertEqual(result, before)
        self.assertEqual(sanitize_governance_pledge(clean), clean)
        self.assertEqual(sanitize_governance_pledge({"insider": [1]}), {"insider": [1]})

    def test_inferred_no_outstanding_has_dates_and_no_personal_denominator(self):
        result = no_outstanding()
        row = result["pledge"][0]
        self.assertEqual(row["status"], "no_outstanding_records")
        self.assertEqual(row["calculation_method"], "inferred_zero")
        self.assertEqual(row["pledge_ratio"], 0)
        self.assertEqual(row["statistics_date"], "2026-09-24")
        self.assertEqual(row["last_explicit_zero_date"], "2026-06-05")
        self.assertEqual(row["target_cutoff"], "2026-09-24")
        self.assertNotIn("holding_amount", row)
        self.assertNotIn("pledged_amount", row)
        self.assertTrue(row["inference"])
        self.assertEqual(row["scope"], "controller_outstanding_status")
        proof = row["evidence"]["market_universe"]
        self.assertEqual(proof["row_count"], 1)
        self.assertEqual(len(proof["sha256"]), 64)
        self.assertTrue(proof["target_absent"])
        self.assertEqual(result["controller_pledge_coverage"]["status"], "available")
        self.assertEqual(result["controller_pledge_coverage"]["observation_basis"], row["observation_basis"])
        self.assertFalse(result["controller_pledge_coverage"]["complete_controller_match"])
        self.assertEqual(sanitize_governance_pledge(result), result)

    def test_explicit_zero_at_target_needs_no_market_inference(self):
        result = no_outstanding(stat_history=[{**ZERO, "end_date": "20260924"}], market_rows=[],
                                market_query_status="not_queried")
        row = result["pledge"][0]
        self.assertEqual(row["calculation_method"], "direct_stat_zero")
        self.assertEqual(row["statistics_date"], "2026-09-24")
        self.assertEqual(row["last_explicit_zero_date"], "2026-09-24")
        self.assertEqual(result["controller_pledge_coverage"]["observation_basis"], row["observation_basis"])
        self.assertNotIn("market_universe", row["evidence"])
        self.assertEqual(sanitize_governance_pledge(result), result)

    def test_recent_market_explicit_zero_is_dated_not_falsely_today(self):
        market = [{**MARKET[0], "end_date": "20260918"}, {**ZERO, "end_date": "20260918"}]
        result = no_outstanding(stat_history=[], market_rows=market, market_date="20260918")
        row = result["pledge"][0]
        self.assertEqual(row["calculation_method"], "direct_stat_zero")
        self.assertEqual(row["statistics_date"], "2026-09-18")
        self.assertEqual(row["target_cutoff"], "2026-09-24")
        self.assertEqual(sanitize_governance_pledge(result), result)

    def test_api_failures_never_convert_old_zero_to_current_zero(self):
        for key in ("detail_query_status", "stat_query_status", "market_query_status"):
            for value in ("failed", "not_queried", "partial", None):
                with self.subTest(key=key, value=value):
                    result = no_outstanding(**{key: value})
                    self.assert_missing(result)
                    if value == "failed":
                        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "query_failed")
                    else:
                        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")
        result = no_outstanding(detail_query_status="failed", stat_history=[{**ZERO, "end_date": "20260924"}])
        self.assert_missing(result)

    def test_failed_market_period_retains_date_checks_and_last_known_zero(self):
        checks = [{"date": "2026-09-24", "status": "success", "row_count": 0},
                  {"date": "2026-09-23", "status": "failed", "row_count": 0}]
        result = no_outstanding(market_query_status="failed", market_date="20260923",
                                market_evidence={**MARKET_EVIDENCE, "complete": False, "date_checks": checks})
        self.assert_missing(result)
        coverage = result["controller_pledge_coverage"]
        self.assertEqual(coverage["status_category"], "query_failed")
        self.assertEqual(coverage["reason"], "market_pledge_stat_query_failed")
        self.assertEqual(coverage["failed_queries"], ["pledge_stat_market"])
        self.assertEqual(coverage["last_explicit_zero_date"], "2026-06-05")
        self.assertEqual(coverage["market_date_checks"], checks)
        checks[0]["status"] = "changed"
        self.assertEqual(coverage["market_date_checks"][0]["status"], "success")

    def test_unqueried_statistics_after_missing_identity_are_not_interface_failure(self):
        data = derive_controller_pledge([], [], ticker=NAURA, cutoff=CUTOFF)
        result = apply_pledge_status(data, ticker=NAURA, cutoff=CUTOFF,
                                    detail_query_status="success", stat_history=[],
                                    stat_query_status="not_queried")
        self.assert_missing(result)
        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")
        self.assertNotIn("failed_queries", result["controller_pledge_coverage"])

    def test_only_empty_detail_or_old_zero_is_unconfirmed(self):
        self.assert_missing(no_outstanding(stat_history=[]))
        result = no_outstanding(market_rows=[], market_query_status="not_queried")
        self.assert_missing(result)
        self.assertEqual(result["controller_pledge_coverage"]["last_explicit_zero_date"], "2026-06-05")
        self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")

    def test_market_universe_must_be_complete_nonempty_and_typed(self):
        for changes in ({"complete": False}, {"scope": "stock"}, {"source_provider": ""},
                        {"source_endpoint": ""}):
            with self.subTest(changes=changes):
                self.assert_missing(no_outstanding(market_evidence={**MARKET_EVIDENCE, **changes}))
        for rows in ([], [MARKET[0], MARKET[0]], [{**MARKET[0], "end_date": "20260918"}],
                     [{**MARKET[0], "pledge_count": None}], [{**MARKET[0], "rest_pledge": None}],
                     [{**MARKET[0], "pledge_count": 0.5}]):
            with self.subTest(rows=rows):
                self.assert_missing(no_outstanding(market_rows=rows))

    def test_inference_requires_active_only_market_and_absent_target(self):
        self.assert_missing(no_outstanding(market_rows=[MARKET[0], {**ZERO, "ts_code": "000001.SZ",
                                                                   "end_date": "20260924"}]))
        positive = {**ZERO, "end_date": "20260924", "pledge_count": 1, "unrest_pledge": 10,
                    "pledge_ratio": 1}
        result = no_outstanding(market_rows=[MARKET[0], positive])
        self.assert_missing(result)
        self.assertEqual(result["controller_pledge_coverage"]["reason"], "company_has_pledges_controller_share_unconfirmed")
        # An active record may round both share quantities to zero, but still has a positive count.
        self.assertIn("pledge", no_outstanding(market_rows=[{**MARKET[0], "unrest_pledge": 0}]))

    def test_recent_market_date_bounds_and_no_future_statistics(self):
        for day in ("20260925", "20260909", "20260605", "invalid", None):
            with self.subTest(day=day):
                self.assert_missing(no_outstanding(market_date=day, market_rows=[{**MARKET[0], "end_date": day}]))
        self.assertIn("pledge", no_outstanding(market_date="20260910", market_rows=[{**MARKET[0], "end_date": "20260910"}]))
        self.assert_missing(no_outstanding(stat_history=[{**ZERO, "end_date": "20260925"}]))

    def test_positive_latest_company_statistic_cannot_reuse_older_zero(self):
        positive = {**ZERO, "end_date": "20260918", "pledge_count": 1, "unrest_pledge": 10,
                    "pledge_ratio": 1}
        self.assert_missing(no_outstanding(stat_history=[ZERO, positive]))
        self.assert_missing(no_outstanding(stat_history=[{**positive, "end_date": "20260924"}],
                                          market_rows=[{**ZERO, "end_date": "20260924"}]))

    def test_explicit_zero_requires_all_three_zero_values_without_conflict(self):
        for key in ("pledge_count", "unrest_pledge", "rest_pledge", "pledge_ratio"):
            for value in (None, True, -1, float("nan"), 1):
                with self.subTest(key=key, value=value):
                    self.assert_missing(no_outstanding(stat_history=[{**ZERO, key: value}]))
        self.assert_missing(no_outstanding(stat_history=[ZERO, {**ZERO, "pledge_count": 1}]))
        self.assert_missing(no_outstanding(stat_history=[{**ZERO, "ts_code": "000001.SZ"}]))

    def test_existing_personal_ratio_remains_authoritative(self):
        original = derive()
        result = apply_pledge_status(original, ticker=CODE, cutoff=CUTOFF, detail_query_status="success",
                                     stat_history=[{**ZERO, "ts_code": CODE}], stat_query_status="success",
                                     market_rows=MARKET, market_date="20260924", market_query_status="success",
                                     market_evidence=MARKET_EVIDENCE)
        self.assertEqual(result["pledge"], original["pledge"])
        self.assertEqual(result["controller_pledge_coverage"]["reason"], "matched_disclosed_cumulative_totals")
        self.assertNotIn("detail_query_status", original["controller_pledge_coverage"])

    def test_visible_incomplete_or_unmatched_details_cannot_be_replaced_by_zero(self):
        cases = [
            ([{**DETAIL, "ann_date": "20260923", "holding_amount": None}], [BASIC]),
            ([{**DETAIL, "holder_name": "另一个股东"}], [BASIC]),
            ([DETAIL], [{**BASIC, "act_name": "包建华、李四"}]),
        ]
        for rows, profiles in cases:
            with self.subTest(rows=rows, profiles=profiles):
                data = derive_controller_pledge(profiles, rows, ticker=CODE, cutoff=CUTOFF)
                original_reason = data["controller_pledge_coverage"]["reason"]
                self.assertEqual(data["controller_pledge_coverage"]["detail_visible_row_count"], 1)
                result = apply_pledge_status(data, ticker=CODE, cutoff=CUTOFF,
                    detail_query_status="success", stat_history=[{**ZERO, "ts_code": CODE}],
                    stat_query_status="success", market_rows=MARKET, market_date="20260924",
                    market_query_status="success", market_evidence=MARKET_EVIDENCE)
                self.assert_missing(result)
                self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")
                self.assertEqual(result["controller_pledge_coverage"]["reason"], original_reason)

    def test_unknown_dates_cannot_turn_nonempty_details_into_zero(self):
        for changes in ({"ann_date": None}, {"ann_date": "invalid"}, {"start_date": "invalid"}):
            with self.subTest(changes=changes):
                data = derive([{**DETAIL, **changes}])
                self.assertEqual(data["controller_pledge_coverage"]["detail_visible_row_count"], 0)
                self.assertEqual(data["controller_pledge_coverage"]["detail_unresolved_row_count"], 1)
                result = apply_pledge_status(data, ticker=CODE, cutoff=CUTOFF,
                    detail_query_status="success", stat_history=[{**ZERO, "ts_code": CODE}],
                    stat_query_status="success", market_rows=MARKET, market_date="20260924",
                    market_query_status="success", market_evidence=MARKET_EVIDENCE)
                self.assert_missing(result)
                self.assertEqual(result["controller_pledge_coverage"]["status_category"], "unconfirmed")

    def test_explicitly_future_details_do_not_contaminate_backfill_zero_status(self):
        for changes in ({"ann_date": "20260925"}, {"start_date": "20260925"}):
            with self.subTest(changes=changes):
                data = derive([{**DETAIL, **changes}])
                self.assertEqual(data["controller_pledge_coverage"]["detail_visible_row_count"], 0)
                self.assertEqual(data["controller_pledge_coverage"]["detail_unresolved_row_count"], 0)
                result = apply_pledge_status(data, ticker=CODE, cutoff=CUTOFF,
                    detail_query_status="success", stat_history=[{**ZERO, "ts_code": CODE}],
                    stat_query_status="success", market_rows=MARKET, market_date="20260924",
                    market_query_status="success", market_evidence=MARKET_EVIDENCE)
                self.assertEqual(result["pledge"][0]["status"], "no_outstanding_records")
                self.assertEqual(sanitize_governance_pledge(result), result)

    def test_sanitizer_rejects_forged_or_damaged_zero_status_evidence(self):
        for key, value in (("holding_amount", 100), ("pledged_amount", 0), ("pledge_ratio", 1),
                           ("inference", False), ("statistics_date", "20260605"),
                           ("last_explicit_zero_date", "20260925"), ("ts_code", ""),
                           ("observation_basis", None),
                           ("calculation_method", "empty_means_zero")):
            with self.subTest(key=key, value=value):
                result = no_outstanding()
                result["pledge"][0][key] = value
                self.assert_missing(sanitize_governance_pledge(result))
        for key, value in (("complete", False), ("target_absent", False), ("sha256", ""),
                           ("row_count", 0), ("all_rows_have_positive_pledge_count", False)):
            with self.subTest(key=key, value=value):
                result = no_outstanding()
                result["pledge"][0]["evidence"]["market_universe"][key] = value
                self.assert_missing(sanitize_governance_pledge(result))
        result = no_outstanding()
        result["pledge"][0]["evidence"]["explicit_zero_statistic"]["pledge_count"] = 1
        self.assert_missing(sanitize_governance_pledge(result))
        for key in ("detail_visible_row_count", "detail_unresolved_row_count"):
            for value in (1, None, False):
                with self.subTest(key=key, value=value):
                    result = no_outstanding()
                    result["pledge"][0]["evidence"][key] = value
                    self.assert_missing(sanitize_governance_pledge(result))

    def test_conflicting_zero_status_records_are_not_spliced(self):
        result = no_outstanding()
        second = no_outstanding(market_date="20260918", market_rows=[{**MARKET[0], "end_date": "20260918"}])
        result["pledges"] = second["pledge"]
        self.assert_missing(sanitize_governance_pledge(result))

    def test_market_digest_is_order_stable_and_changes_with_underlying_data(self):
        second = {**MARKET[0], "ts_code": "000001.SZ"}
        left = no_outstanding(market_rows=[MARKET[0], second])
        right = no_outstanding(market_rows=[second, MARKET[0]])
        changed = no_outstanding(market_rows=[{**second, "pledge_count": 2}, MARKET[0]])
        digest = lambda result: result["pledge"][0]["evidence"]["market_universe"]["sha256"]
        self.assertEqual(digest(left), digest(right))
        self.assertNotEqual(digest(left), digest(changed))


if __name__ == "__main__":
    unittest.main()
