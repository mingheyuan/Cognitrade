"""Check source order and the date boundary without requesting live data."""

from datetime import date, timedelta
from unittest.mock import patch

from domain_packs.finance_ashare.skills.uzi_source_snapshot import skill as source
from research_system.adapters.akshare.catalyst import AkShareCatalystAdapter
from research_system.adapters.akshare.sector import AkShareSectorAdapter


def test_archived_reports_are_date_sorted_then_limited_without_live_lookups() -> None:
    end = date(2026, 7, 14)
    rows = [
        {"published_at": (end - timedelta(days=i)).isoformat()}
        for i in (366, -1, *range(13, -1, -1))
    ]
    skill = source.ResearchSnapshotSkill()
    with (
        patch.object(
            AkShareCatalystAdapter, "get_symbol_research_reports", return_value=rows
        ) as lookup,
        patch.object(skill, "_safe_search") as search,
        patch.object(skill, "_safe_browser") as browser,
    ):
        result = skill.run(query="研究", symbol="600519.SH", as_of_date=end)
    lookup.assert_called_once_with(symbol="600519.SH", limit=50, as_of_date=end)
    search.assert_not_called()
    browser.assert_not_called()
    assert result["facts"]["reports"] == rows[::-1][:10]
    assert result["source_trace"] == [
        {"source_id": "em_data", "status": "available", "count": 10}
    ]


def test_historical_risk_news_preserves_the_window_and_skipped_search_trace() -> None:
    end = date(2026, 3, 31)
    rows = [{"date": (end - timedelta(days=i)).isoformat()} for i in (-1, 365, 366)]
    skill = source.TrapSnapshotSkill()
    with (
        patch.object(
            AkShareCatalystAdapter, "get_symbol_news", return_value=rows
        ) as lookup,
        patch.object(skill, "_safe_news") as news,
        patch.object(skill, "_safe_search") as search,
        patch.object(skill, "_safe_hottrend") as hot,
    ):
        result = skill.run(query="调查", symbol="600519.SH", as_of_date=end)
    lookup.assert_called_once_with(symbol="600519.SH", limit=50)
    news.assert_not_called()
    search.assert_not_called()
    hot.assert_not_called()
    assert result["facts"]["news"] == [rows[1]]
    assert result["source_trace"][-1] == {
        "source_id": "ddgs",
        "status": "not_queried",
        "reason_code": "unbounded_search_not_pit_safe",
    }


def test_macro_preserves_failed_benchmark_before_successful_web_and_news() -> None:
    skill = source.MacroSnapshotSkill()
    with (
        patch.object(
            AkShareSectorAdapter,
            "get_benchmark_snapshot",
            side_effect=TimeoutError("offline"),
        ),
        patch.object(
            skill,
            "_safe_search",
            return_value={
                "results": [{"title": "item"}],
                "source_trace": [{"source_id": "search"}],
            },
        ),
        patch.object(
            skill,
            "_safe_news",
            return_value={
                "sources": {"one": []},
                "source_trace": [{"source_id": "feed"}],
            },
        ),
    ):
        result = skill.run(query="行业", symbol="600519.SH")
    assert [item["source_id"] for item in result["source_trace"]] == [
        "em_push2",
        "search",
        "feed",
    ]
    assert result["source_trace"][0]["status"] == "provider_unavailable"
    assert result["facts"]["availability"] == "available"
    assert result["source"]["source_id"] == "ddgs"
