"""The SDK may raise an untyped error even when the snapshot contract is stable."""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, call, patch

import pytest

from domain_packs.finance_ashare.skills.fund_snapshot.skill import FundSnapshotSkill
from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import (
    FundHoldersSnapshotSkill,
    UziSourceSnapshotSkill,
)
from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter


class JavaScriptError(Exception):
    """Simulate an SDK failure outside the HTTP and table error hierarchy."""


def test_fund_holders_preserve_sdk_category(caplog: pytest.LogCaptureFixture) -> None:
    with patch("akshare.stock_fund_stock_holder", side_effect=JavaScriptError("private")) as loader:
        result = FundHoldersSnapshotSkill().run(symbol="600519", query="基金持仓")
    loader.assert_called_once_with(symbol="600519")
    assert result["degrade_reason"] == "fund_holders_provider_unavailable"
    assert result["source_trace"] == [
        {"source_id": "sina", "status": "provider_unavailable", "error_type": "JavaScriptError"}
    ]
    assert "snapshots.fund_holders failed" in caplog.text
    assert "private" not in caplog.text


def test_failed_industry_queries_preserve_source_order_and_wait_budget() -> None:
    skill = UziSourceSnapshotSkill()
    with (
        patch("akshare.stock_individual_info_em", side_effect=TimeoutError("private")) as info,
        patch("akshare.stock_profile_cninfo", side_effect=JavaScriptError("private")) as profile,
        patch("research_system.adapters.akshare.queries.sleep") as wait,
        patch.object(skill, "_safe_search", return_value={}),
        patch.object(skill, "_safe_browser", return_value={}),
    ):
        result = skill._industry_context("600519")
    assert info.call_count == profile.call_count == 3
    assert wait.call_args_list == [call(1.0), call(2.0), call(1.0), call(2.0)]
    assert result["data_gap"] == ["industry_missing"]
    assert result["_source_trace"] == [
        {"source_id": "em_data", "status": "provider_unavailable", "error_type": "TimeoutError"},
        {"source_id": "cninfo", "status": "provider_unavailable", "error_type": "JavaScriptError"},
    ]


def test_industry_pe_keeps_seven_independent_candidates() -> None:
    with patch("akshare.stock_industry_pe_ratio_cninfo", side_effect=JavaScriptError("private")) as loader:
        result = UziSourceSnapshotSkill._cninfo_market_weighted_pe(as_of_date=date(2026, 11, 12))
    assert result == (None, None, None)
    assert [row.kwargs["date"] for row in loader.call_args_list] == [
        "20261111", "20261110", "20261109", "20261108", "20261107", "20261106", "20261105",
    ]


def test_peer_failure_does_not_produce_zero_roe() -> None:
    with patch("akshare.stock_financial_analysis_indicator_em", side_effect=[None, JavaScriptError()]):
        peers, result, trace = UziSourceSnapshotSkill._enrich_local_peer_roe(
            target_symbol="600519", peers=[{"symbol": "000858"}]
        )
    assert result["peer_count"] == 0
    assert result["peer_average"] is None
    assert peers[0]["roe"] is None
    assert peers[0]["roe_status"] == "provider_unavailable"
    assert trace[1]["error_type"] == "JavaScriptError"


def test_fund_sdk_failure_still_uses_existing_archive_request() -> None:
    response = Mock(text='var apidata={"content":""};')
    with (
        patch("akshare.fund_portfolio_hold_em", side_effect=JavaScriptError("private")) as portfolio,
        patch("requests.get", return_value=response) as archive,
    ):
        result = FundSnapshotSkill().holdings_loader("020464", "2026")
    portfolio.assert_called_once_with(symbol="020464", date="2026")
    archive.assert_called_once()
    assert archive.call_args.kwargs["params"]["code"] == "020464"
    assert result == []


def test_news_and_trend_failures_retain_distinct_statuses() -> None:
    with (
        patch.object(UziNewsAdapter, "get_news", side_effect=TimeoutError("private")),
        patch.object(UziHotTrendAdapter, "get_mentions", side_effect=ValueError("private")),
    ):
        news = UziSourceSnapshotSkill._safe_news(symbol="600519", name="贵州茅台")
        trend = UziSourceSnapshotSkill._safe_hottrend(symbol="600519", name="贵州茅台")
    assert news["source_trace"] == [
        {"source_id": "uzi_news_http", "status": "provider_unavailable", "error_type": "TimeoutError"}
    ]
    assert trend["source_trace"] == [
        {"source_id": "hottrend", "status": "provider_unavailable", "error_type": "ValueError"}
    ]
