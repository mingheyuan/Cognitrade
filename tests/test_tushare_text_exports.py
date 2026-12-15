from datetime import date, timedelta
from typing import cast
from unittest.mock import Mock, patch

from research_system.adapters.tushare import text
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_text_adapter as exports
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries


def test_text_and_macro_exports_share_one_implementation() -> None:
    assert exports.collect_text_dimension is text.collect_text_dimension
    assert exports.fetch_bounded_rows is text.fetch_bounded_rows
    assert exports.extract_text_context is text.extract_text_context
    assert exports.collect_macro_evidence is text.collect_macro_evidence


def test_rank_history_uses_inclusive_calendar_windows_and_keeps_invalid_rank_rows() -> (
    None
):
    target = date(2026, 9, 24)
    query = DimensionQueries(Mock(timeout=1), target)
    code = "002371.SZ"
    observations: Rows = [
        {
            "ts_code": code,
            "trade_date": (target - timedelta(days=offset)).strftime("%Y%m%d"),
            "rank": value,
            "concept": concept,
        }
        for offset, value, concept in [
            (180, 1, "[]"),
            (179, 2, '["历史"]'),
            (30, 5, "[]"),
            (29, "38", '["芯片","芯片"]'),
            (0, "—", "[bad"),
        ]
    ]
    with patch.object(query, "rows", side_effect=[[], [], observations, []]) as rows:
        data = text.collect_text_dimension("17_sentiment", query, code, historical=True)
    ranks = cast(dict[str, Rows], data["stock_popularity"])
    assert [row["rank"] for row in ranks["ths_30d"]] == ["—", "38"]
    assert [row["rank"] for row in ranks["ths_latest_180d"]] == ["—", "38", 5, 2]
    metrics = cast(dict[str, object], data["hot_trend_mentions"])
    assert metrics["best_rank_30d"] == 38
    assert metrics["concepts"] == ["芯片", "历史"]
    assert [call.args[0] for call in rows.call_args_list] == [
        "irm_qa_sz",
        "dc_hot",
        "ths_hot",
        "news",
    ]
    assert all("_published_at" not in item for item in observations)


def test_announcements_use_existing_query_diagnostics_for_coverage() -> None:
    q = DimensionQueries(Mock(timeout=1), date(2026, 9, 24))
    q.errors.append({"api": "anns_d", "error_type": "ResponseTruncated"})
    row = {"ann_date": "20260921", "ts_code": "600000.SH", "title": "合同公告"}
    with patch.object(q, "rows", side_effect=[[row], []]):
        data = text.collect_text_dimension("15_events", q, "600000.SH")
    coverage = cast(dict[str, object], data["events_query_coverage"])
    assert coverage["catalog_complete"] is False
    assert coverage["total_announcements"] == 1
