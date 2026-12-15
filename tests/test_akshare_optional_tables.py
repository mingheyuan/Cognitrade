"""Optional table failure classifications and partial snapshots."""

from __future__ import annotations

from unittest.mock import Mock, call, patch

import pandas as pd
import pytest

from research_system.adapters.akshare import queries
from research_system.adapters.vendors import akshare_fundamental_adapter as fundamentals
from research_system.adapters.vendors import akshare_sentiment_adapter as sentiment
from research_system.adapters.vendors.provider_execution import SourceFailure
from research_system.contracts.providers import ProviderError


@pytest.mark.parametrize(
    ("error", "reason", "retryable"),
    [
        (TimeoutError("private upstream"), "provider_unavailable", True),
        (
            PermissionError("permission denied private upstream"),
            "provider_unavailable",
            False,
        ),
        (RuntimeError("rate limit private upstream"), "rate_limited", True),
        (ValueError("schema private upstream"), "parse_failed", False),
        (ValueError("empty result private upstream"), "no_data", False),
    ],
)
def test_last_failure_decides_the_optional_table_status(
    error: Exception, reason: str, retryable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    fetch = Mock(side_effect=[ValueError("no data"), TimeoutError(), error])
    with patch.object(queries, "sleep") as wait, pytest.raises(SourceFailure) as caught:
        queries.call_with_retry(fetch, retries=3, delay_seconds=0.25)
    assert wait.call_args_list == [call(0.25), call(0.5)]
    assert fetch.call_count == 3
    assert caught.value.reason_code == reason
    assert caught.value.retryable is retryable
    assert caught.value.error_type == type(error).__name__
    assert caught.value.__context__ is None
    assert "private upstream" not in str(caught.value) + caplog.text


def test_already_classified_error_preserves_retry_decision() -> None:
    failure = ProviderError("provider_unavailable", False)
    with pytest.raises(ProviderError) as caught:
        queries.call_with_retry(Mock(side_effect=failure), retries=1, delay_seconds=0.5)
    assert caught.value is failure


@pytest.mark.parametrize("available", [True, False])
def test_missing_and_unavailable_tables_remain_distinct(
    available: bool, caplog: pytest.LogCaptureFixture
) -> None:
    sdk = Mock()
    sdk.stock_financial_abstract_ths.return_value = pd.DataFrame([{"净利润": 31}])
    for fn in (
        sdk.stock_financial_analysis_indicator,
        sdk.stock_financial_abstract_new_ths,
        sdk.stock_financial_benefit_new_ths,
        sdk.stock_financial_debt_new_ths,
        sdk.stock_financial_cash_new_ths,
    ):
        fn.return_value = pd.DataFrame()
    for fn in (sdk.stock_balance_sheet_by_report_em, sdk.stock_individual_info_em):
        if available:
            fn.return_value = pd.DataFrame()
        else:
            fn.side_effect = ConnectionError("private upstream")
    with patch.object(fundamentals, "ak", sdk), patch.object(queries, "sleep"):
        result = fundamentals.AkShareFundamentalAdapter().get_fundamental_snapshot(
            symbol="600519"
        )
    assert result["financial_abstract"] == {"净利润": 31}
    state = "missing" if available else "unavailable"
    assert result["data_gap"] == [f"individual_info_{state}", f"balance_sheet_{state}"]
    assert ("akshare.balance_sheet failed" in caplog.text) is not available
    assert "private upstream" not in caplog.text + repr(result)


def test_news_failure_does_not_discard_ranking() -> None:
    sdk = Mock()
    sdk.stock_hot_rank_detail_em.return_value = pd.DataFrame()
    sdk.stock_hot_keyword_em.return_value = pd.DataFrame()
    sdk.stock_hot_rank_latest_em.return_value = pd.DataFrame([{"排名": 3}])
    sdk.stock_news_em.side_effect = TimeoutError()
    with patch.object(sentiment, "ak", sdk), patch.object(queries, "sleep"):
        result = sentiment.AkShareSentimentAdapter().get_sentiment_snapshot(
            symbol="600519"
        )
    assert result["hot_rank_latest"] == [{"排名": 3}]
    assert result["news_samples"] == []
    assert sdk.stock_news_em.call_count == 2
