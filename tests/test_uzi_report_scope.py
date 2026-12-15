"""Fixed report scoping must precede both document extraction and display limits."""

from copy import deepcopy

from domain_packs.finance_ashare.subagents.report_scope import (
    parse_report_scope,
    symbol_identity,
)
from domain_packs.finance_ashare.subagents.uzi_qualitative_deep_dive import (
    project_company_snapshots,
)


def test_legacy_rows_stay_local_when_ownership_is_ambiguous() -> None:
    local = {"snapshot_type": "industry", "snapshot_date": "2026-10-01"}
    rows = [local, {"symbol": "600519"}, {"symbol": "00700.HK"}]
    result = parse_report_scope(rows, {})
    assert result.rows == [local]
    assert result.target is None
    assert result.symbol is None
    assert result.as_of_date == "2026-10-01"


def test_symbol_routing_preserves_the_latest_equivalent_spelling() -> None:
    rows = [{"symbol": "600519"}, {"symbol": "600519.SH"}]
    result = parse_report_scope(rows, {})
    assert result.rows == rows
    assert result.symbol == "600519.SH"
    assert result.target == symbol_identity("600519")
    assert symbol_identity("600519.SZ") != result.target


def test_infer_dates_before_excluding_unsafe_rows_but_cutoffs_after() -> None:
    rows = [
        {"snapshot_date": "2026-11-01", "query_manifest": {"cutoff_at": "one"}},
        {
            "snapshot_date": "2026-11-01",
            "query_manifest": {
                "requested_as_of_date": "2026-11-02",
                "pit_safe": False,
                "cutoff_at": "two",
            },
        },
    ]
    result = parse_report_scope(rows, {})
    assert result.rows == rows[:1]
    assert result.as_of_date is None
    assert result.cutoff_at == "one"


def test_explicit_day_and_ticker_restrict_materialized_rows() -> None:
    rows = [
        {"symbol": "600519.SH", "snapshot_date": "2026-11-01"},
        {"symbol": "600519", "snapshot_date": "2026-11-03"},
        {"symbol": "00700.HK", "snapshot_date": "2026-11-01"},
    ]
    result = parse_report_scope(rows, {"ticker": "600519", "as_of_date": "2026-11-02"})
    assert result.rows == rows[:1]
    assert result.rows[0] is rows[0]


def test_conflicting_cutoffs_do_not_select_a_winner() -> None:
    rows = [{"query_manifest": {"cutoff_at": value}} for value in ("one", "two")]
    assert parse_report_scope(rows, {}).cutoff_at is None


def test_company_projection_keeps_metadata_and_limits_fact_types() -> None:
    rows: list[dict[str, object]] = [
        {"snapshot_type": "market", "facts": {"sector": "中药"}},
        {"snapshot_type": "kline", "snapshot_id": "s1", "facts": {"close": 7}},
    ]
    before = deepcopy(rows)
    company, quotes = project_company_snapshots(rows)
    assert company == rows[0]
    assert quotes == {
        "snapshot_type": "kline",
        "snapshot_id": "s1",
        "facts_view_status": "outside_company_background_view_not_missing",
    }
    assert rows == before
