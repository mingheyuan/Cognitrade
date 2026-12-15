from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from research_system.adapters.vendors import tushare_margin as margin
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.provider_execution import merge_preferred_fields
from domain_packs.finance_ashare.native_sources import merge_native_missing

CODE = "002371.SZ"


def row(day="20260923", balance=100, **extra):
    return {"ts_code": CODE, "trade_date": day, "rzye": balance, **extra}


class Queries:
    def __init__(self, rows, target=date(2026, 9, 24), cutoff=None, closed=(), calendar_fail=False):
        self.target, self.cutoff_at = target, cutoff
        self.data, self.closed, self.calendar_fail = rows, closed, calendar_fail

    def rows(self, api, **params):
        if api == "margin_detail":
            if isinstance(self.data, Exception):
                raise self.data
            return deepcopy(self.data)
        if api == "trade_cal":
            if self.calendar_fail:
                raise ConnectionError("calendar unavailable")
            start, end = margin.parse_margin_day(params["start_date"]), margin.parse_margin_day(params["end_date"])
            return [{"cal_date": day.strftime("%Y%m%d"), "is_open": int(day.weekday() < 5 and day not in self.closed)}
                    for i in range((end-start).days+1) if (day := start+timedelta(days=i))]
        return []


def test_cutoff_excludes_same_day_and_keeps_target_stock_balances_and_trend():
    q = Queries([row("20260921", 100), row("20260922", 110), row("20260923", 90), row("20260924", 999),
                 row("20260923", 999, ts_code="000001.SZ"), row("20260920", None)])
    result = margin.collect_margin(q, CODE)
    assert [r["trade_date"] for r in result["margin_recent"]] == ["20260921", "20260922", "20260923"]
    detail = result["margin_trend_details"]
    assert (detail["change_cny"], detail["change_pct"], detail["direction"]) == (-10, -10, "down")
    assert result["margin_recent"][-1]["available_at"] == "2026-09-24T09:30:00+08:00"
    assert not result["margin_recent"][-1]["publication_time_exact"]
    assert "published_at" not in result["margin_recent"][-1]
    assert result["_field_provenance"]["margin_trend"]["origin"] == "derived"


@pytest.mark.parametrize("hour,count", [(8, 0), (10, 1)])
def test_friday_waits_for_monday_open(hour, count):
    q = Queries([row("20260918")], target=date(2026, 9, 21),
                cutoff=datetime(2026, 9, 21, hour, tzinfo=margin.SHANGHAI))
    result = margin.collect_margin(q, CODE)
    assert len(result.get("margin_recent", [])) == count


def test_holiday_does_not_release_previous_session_early():
    q = Queries([row("20260924")], target=date(2026, 9, 27), closed={date(2026, 9, 25)})
    assert "margin_recent" not in margin.collect_margin(q, CODE)
    q.target = date(2026, 9, 28)
    result = margin.collect_margin(q, CODE)
    assert result["margin_recent"][0]["available_at"] == "2026-09-28T09:30:00+08:00"


def test_actual_timestamp_overrides_schedule_but_late_or_invalid_timestamp_is_excluded():
    q = Queries([row("20260923", published_at="2026-09-24T08:10:00+08:00"),
                 row("20260922", published_at="2026-09-24T09:00:00+08:00"),
                 row("20260921", published_at="invalid")],
                cutoff=datetime(2026, 9, 24, 8, 30, tzinfo=margin.SHANGHAI), calendar_fail=True)
    result = margin.collect_margin(q, CODE)
    assert len(result["margin_recent"]) == 1
    assert result["margin_recent"][0]["publication_time_exact"] is True
    assert "margin_trend" not in result


def test_date_only_publication_is_not_an_exact_midnight_timestamp():
    q = Queries([row(published_at="2026-09-24")], cutoff=datetime(2026, 9, 24, 9, tzinfo=margin.SHANGHAI))
    assert "margin_recent" not in margin.collect_margin(q, CODE)


@pytest.mark.parametrize("failure", [False, True])
def test_no_data_and_calendar_failure_never_produce_zero_balance(failure):
    q = Queries([row()] if failure else [], calendar_fail=failure)
    result = margin.collect_margin(q, CODE)
    assert "margin_recent" not in result and "margin_trend" not in result
    if failure:
        assert result["margin_coverage"]["excluded_records"]["disclosure_calendar_unverified"] == 1


@pytest.mark.parametrize("balance", [None, -1, float("nan"), float("inf"), True])
def test_invalid_financing_balances_are_excluded(balance):
    assert "margin_recent" not in margin.collect_margin(Queries([row(balance=balance)]), CODE)


def test_zero_balance_is_valid_and_zero_denominator_has_no_percentage():
    result = margin.collect_margin(Queries([row("20260922", 0), row("20260923", 100)]), CODE)
    assert result["margin_trend_details"]["change_pct"] is None
    assert result["margin_trend_details"]["direction"] == "up"
    result = margin.collect_margin(Queries([row("20260922", 0), row("20260923", 0)]), CODE)
    assert result["margin_trend_details"]["direction"] == "flat"


def test_cap_is_last20_unique_visible_rows_and_conflicting_duplicates_are_rejected():
    records = [row((date(2026, 8, 1)+timedelta(days=i)).strftime("%Y%m%d"), i,
                   published_at="2026-09-01T08:00:00+08:00") for i in range(30)]
    records += [deepcopy(records[-1])]
    records += [row("20260830", 999, published_at="2026-09-01T08:00:00+08:00")]
    result = margin.collect_margin(Queries(records), CODE)
    assert len(result["margin_recent"]) == 20
    assert result["margin_recent"][-1]["trade_date"] == "20260829"
    assert result["margin_coverage"]["excluded_records"]["conflicting_same_day_records"] == 1


def test_normal_and_preferred_dimension_share_disclosure_and_trend_logic():
    q = Queries([row("20260922", 100), row("20260923", 90), row("20260924", 999)])
    with patch.object(router, "enrich_capital_flow", create=True):
        # The router imports the actual enrichment function locally; no network
        # is needed because this fake answers the extra APIs with empty lists.
        result = router.collect_capital_flow(q, CODE)
    assert [r["trade_date"] for r in result["margin_recent"]] == ["20260922", "20260923"]
    assert result["margin_trend_details"]["change_pct"] == -10


def test_all_failed_capital_queries_do_not_make_diagnostics_an_observation():
    q = Queries(PermissionError("permission denied"))
    assert router.collect_capital_flow(q, CODE) == {}


def test_lower_source_trend_cannot_be_joined_to_preferred_single_observation():
    primary = margin.collect_margin(Queries([row("20260923", 100)]), CODE)
    secondary = margin.collect_margin(Queries([row("20260922", 100), row("20260923", 200)]), CODE)
    for merged in [router.merge_dimension_fields(primary, secondary),
                   merge_preferred_fields(primary, secondary, "official", {})]:
        assert len(merged["margin_recent"]) == 1
        assert "margin_trend" not in merged
        assert merged["margin_trend_details"]["status"] == "insufficient_observations"


def test_native_wrong_market_slice_and_placeholder_do_not_fill_preferred_margin_gap():
    primary = margin.collect_margin(Queries([], calendar_fail=True), CODE)
    result = merge_native_missing({"data": primary, "source": "proxy"},
        {"data": {"margin_recent": [{"证券代码": "000001", "融资余额": 999}], "margin_trend": "近5日1条"}, "source": "native"})
    assert not result["data"].get("margin_recent")
    assert not result["data"].get("margin_trend")


def test_official_observation_replaces_failed_proxy_coverage_as_one_group():
    primary = margin.collect_margin(Queries(PermissionError()), CODE)
    secondary = margin.collect_margin(Queries([row("20260922", 100), row("20260923", 200)]), CODE)
    result = router.merge_dimension_fields(primary, secondary)
    assert result["margin_coverage"]["status"] == "available"
    assert result["margin_trend_details"]["change_pct"] == 100
