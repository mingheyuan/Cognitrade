"""Offline evidence and display failures must retain distinct outcomes."""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.skills.policy_snapshot.skill import PolicySnapshotSkill
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    notify_stage_progress,
)
from domain_packs.finance_ashare.tools.fund_master import FundSecurityMaster
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter


@pytest.mark.parametrize("error", [TimeoutError("offline"), ValueError("malformed fund catalog")])
def test_catalog_failure_is_not_a_missing_fund(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    catalog = FundSecurityMaster(catalog_loader=Mock(side_effect=error))
    result = catalog.resolve("基金 020464")
    assert result.fund_codes == []
    assert result.source == "fund_catalog_unavailable"
    assert result.provider_error == type(error).__name__
    assert "fund.catalog failed type=" in caplog.text
    assert str(error) not in caplog.text


def test_observer_failure_retains_stage_count(caplog: pytest.LogCaptureFixture) -> None:
    progress = {"completed_stages": 2, "total_stages": 3}
    notify_stage_progress(Mock(side_effect=OSError("private content")), progress)
    assert progress == {"completed_stages": 2, "total_stages": 3}
    assert "uzi.stage_progress failed type=OSError count=" in caplog.text
    assert "private content" not in caplog.text


def test_disabled_live_news_is_not_a_historical_provider_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = PolicySnapshotSkill()
    with (
        patch.object(policy.adapter, "get_policy_snapshot", return_value={"policy_signals": ["public"]}),
        patch("research_system.runtime.platform.settings.Settings.from_env", return_value=Mock()),
        patch("research_system.adapters.vendors.uzi_policy_search.collect_policy_search",
              return_value={"data": {"query_window": {"date": "2026-11-12"}}}),
        patch.object(UziNewsAdapter, "get_news") as news,
        patch.object(UziWebSearchAdapter, "search") as web,
    ):
        row = policy.run(query="机械", sector="机械", as_of_date=date(2026, 11, 12))
    news.assert_not_called()
    web.assert_not_called()
    assert row["source_trace"][-1] == {
        "provider_id": "uzi_news_policy", "source_id": "uzi_news_http",
        "status": "not_queried", "reason_code": "unbounded_news", "error_type": None,
    }
    assert "policy.news failed" not in caplog.text


def test_live_news_timeout_preserves_policy_signal(caplog: pytest.LogCaptureFixture) -> None:
    policy = PolicySnapshotSkill()
    with (
        patch.object(policy.adapter, "get_policy_snapshot", return_value={"policy_signals": ["public"]}),
        patch.object(UziNewsAdapter, "get_news", side_effect=TimeoutError("secret endpoint")),
        patch.object(UziWebSearchAdapter, "search", return_value={"results": []}),
    ):
        row = policy.run(query="机械", sector="机械")
    assert row["facts"]["policy_signals"] == ["public"]
    assert row["source_trace"][-1] == {
        "provider_id": "uzi_news_policy", "source_id": "uzi_news_http",
        "status": "provider_unavailable", "reason_code": None, "error_type": "TimeoutError",
    }
    assert "policy.news failed type=TimeoutError count=" in caplog.text
    assert "secret endpoint" not in caplog.text
