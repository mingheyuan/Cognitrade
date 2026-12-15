from copy import deepcopy
from datetime import date, timedelta

import pytest

from research_system.adapters.vendors import holder_count_history as holders
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors.provider_execution import merge_preferred_fields
from research_system.adapters.vendors.tushare_signal_adapter import TuShareCapitalFlowAdapter
from domain_packs.finance_ashare.native_sources import merge_native_missing

CODE = "002371.SZ"


def row(day, count, announced="20260820", **extra):
    return {"ts_code": CODE, "end_date": day, "ann_date": announced, "holder_num": count, **extra}


def quarterly(counts=(100, 90, 80, 70)):
    return [row(day, count) for day, count in zip(("20250930", "20251231", "20260331", "20260630"), counts)]


class Queries:
    def __init__(self, rows, target=date(2026, 9, 24)):
        self.target, self.data, self.calls = target, rows, []

    def rows(self, api, **params):
        self.calls.append((api, params))
        if api != "stk_holdernumber":
            return []
        if isinstance(self.data, Exception):
            raise self.data
        return deepcopy(self.data)


def test_three_changes_use_four_exact_quarter_ends_and_preserve_long_irregular_history():
    irregular = [row((date(2026, 7, 1) + timedelta(days=i)).strftime("%Y%m%d"), 200 + i) for i in range(70)]
    q = Queries(quarterly() + irregular)
    result = holders.collect_holder_history(q, CODE)
    assert len(result["holder_count_history"]) == 74
    assert len(result["holder_count_quarterly"]) == 4
    assert result["holders_trend"] == "连续3个季度下降"
    basis = result["holders_trend_basis"]
    assert basis["continuous_three_quarter_trend_verified"] is True
    assert [r["change_count"] for r in basis["changes"]] == [-10, -10, -10]
    assert basis["expected_quarter_ends"] == ["2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30"]
    assert q.calls[0][1] == {"ts_code": CODE, "start_date": "20230924", "end_date": "20260924", "paginate": True}
    assert all(r["股东户数-本次"] == r["holder_num"] == r["股东户数"] for r in result["holder_count_history"])
    assert result["_field_provenance"]["holders_trend"]["origin"] == "derived"


@pytest.mark.parametrize("counts,label", [((100, 110, 90, 80), "近3个季度波动"),
    ((100, 110, 120, 130), "连续3个季度上升"), ((100, 100, 100, 100), "连续3个季度持平"),
    ((100, 99, 98, 97), "连续3个季度下降"), ((100, 90, 90, 80), "近3个季度波动")])
def test_monotonicity_not_endpoint_percentage(counts, label):
    result = holders.collect_holder_history(Queries(quarterly(counts)), CODE)
    assert result["holders_trend"] == label


@pytest.mark.parametrize("records,missing", [
    (quarterly()[1:], ["2025-09-30"]),
    ([quarterly()[0], quarterly()[1], quarterly()[3]], ["2026-03-31"]),
    ([row("20250701", 200), row("20260710", 100), row("20260918", 80)], []),
    (quarterly() + [row("20260930", None, "20261020")], ["2026-09-30"]),
])
def test_missing_quarters_never_claim_continuous_trend(records, missing):
    result = holders.collect_holder_history(Queries(records, date(2026, 10, 23)), CODE)
    assert result["holders_trend"].startswith("证据不足")
    assert result["holders_trend_basis"]["missing_quarter_ends"] == missing
    assert result["holders_trend_basis"]["changes"] == []
    assert result["holders_trend_basis"]["continuous_three_quarter_trend_verified"] is False


def test_announcement_cutoff_revision_and_stock_filter_apply_before_quarter_selection():
    records = quarterly() + [row("20260630", 60, "20260924"), row("20260630", 999, "20260925"),
        row("20260331", 999, "20260801", f_ann_date="20260925"),
        row("20260930", 999, "20260924"), row("20260630", 999, ts_code="000001.SZ"),
        row("20260630", 999, ""), row("20230831", 999)]
    result = holders.collect_holder_history(Queries(records), CODE)
    assert len(result["holder_count_history"]) == 4
    assert result["holder_count_history"][0]["holder_num"] == 60
    assert result["holder_count_history"][0]["effective_ann_date"] == "2026-09-24"
    assert result["holder_count_coverage"]["excluded_records"]["missing_or_future_announcement"] == 3
    assert result["holders_trend_basis"]["changes"][-1]["current_count"] == 60


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), True, 0, -1, 1.5])
def test_invalid_or_zero_counts_do_not_silently_become_quarter_evidence(value):
    records = quarterly() + [row("20260630", value, "20260924")]
    result = holders.collect_holder_history(Queries(records), CODE)
    assert len(result["holder_count_history"]) == 3
    assert result["holders_trend_basis"]["missing_quarter_ends"] == ["2026-06-30"]


def test_conflicting_latest_counts_are_not_selected_by_response_order():
    records = quarterly() + [row("20260630", 60), row("20260630", 60)]
    for source in (records, list(reversed(records))):
        result = holders.collect_holder_history(Queries(source), CODE)
        assert result["holders_trend_basis"]["missing_quarter_ends"] == ["2026-06-30"]


@pytest.mark.parametrize("source,status", [([], "no_visible_observations"), (ConnectionError(), "request_failed")])
def test_empty_and_failed_are_distinct_and_neither_fills_a_numeric_zero(source, status):
    result = holders.collect_holder_history(Queries(source), CODE)
    assert result["holder_count_coverage"]["status"] == status
    assert "holders_trend" not in result and "holder_count_history" not in result


def test_lower_source_cannot_mix_history_and_signal_and_native_wrong_label_is_blocked():
    primary = holders.collect_holder_history(Queries([row("20260918", 70)]), CODE)
    secondary = holders.collect_holder_history(Queries(quarterly()), CODE)
    for merged in [router.merge_dimension_fields(primary, secondary),
                   merge_preferred_fields(primary, secondary, "official", {})]:
        assert len(merged["holder_count_history"]) == 1
        assert merged["holder_count_quarterly"] == []
        assert merged["holders_trend"].startswith("证据不足")
    native = {"data": {"holder_count_history": [row("20260918", 999)], "holders_trend": "3 季连降"}}
    for current in (primary, holders.collect_holder_history(Queries([]), CODE)):
        merged = merge_native_missing({"data": current, "source": "proxy"}, native)["data"]
        assert merged.get("holders_trend") != "3 季连降"
        assert merged.get("holder_count_history") == current.get("holder_count_history")


def test_empty_proxy_falls_back_to_official_as_one_observation():
    primary = holders.collect_holder_history(Queries([]), CODE)
    secondary = holders.collect_holder_history(Queries(quarterly()), CODE)
    for merged in [router.merge_dimension_fields(primary, secondary),
                   merge_preferred_fields(primary, secondary, "official", {})]:
        assert merged["holder_count_coverage"]["status"] == "available"
        assert merged["holders_trend"] == "连续3个季度下降"


def test_normal_and_backfill_adapter_share_policy_and_announcement_cutoff(monkeypatch):
    from tests.test_tushare_dimension_router import DimensionClientStub
    records = quarterly() + [row("20260930", 60, "20261020")]
    clients = []
    def client(*args, **kwargs):
        clients.append(DimensionClientStub({"stk_holdernumber": records}))
        return clients[-1]
    monkeypatch.setattr("research_system.adapters.vendors.tushare_signal_adapter.create_tushare_client", client)
    adapter = TuShareCapitalFlowAdapter("test")
    normal = adapter.get_capital_flow_snapshot(symbol=CODE, as_of_date=date(2026, 10, 23))
    backfill = adapter.get_capital_flow_snapshot(symbol=CODE, as_of_date=date(2026, 9, 24))
    assert len(normal["holder_count_quarterly"]) == 5
    assert len(backfill["holder_count_quarterly"]) == 4
    assert normal["holders_trend_basis"]["latest_reported_quarter"] == "2026-09-30"
    assert backfill["holders_trend_basis"]["latest_reported_quarter"] == "2026-06-30"
    assert all(r["ann_date"] <= "20260924" for r in backfill["holder_count_history"])
