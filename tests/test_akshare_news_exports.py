from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from research_system.adapters.akshare import catalyst, policy, sentiment
from research_system.adapters.vendors import (
    akshare_catalyst_adapter,
    akshare_policy_adapter,
    akshare_sentiment_adapter,
)


def test_original_news_exports() -> None:
    assert (
        akshare_catalyst_adapter.AkShareCatalystAdapter
        is catalyst.AkShareCatalystAdapter
    )
    assert (
        akshare_catalyst_adapter.describe_disclosure_error
        is catalyst.describe_disclosure_error
    )
    assert akshare_policy_adapter.AkSharePolicyAdapter is policy.AkSharePolicyAdapter
    assert (
        akshare_sentiment_adapter.AkShareSentimentAdapter
        is sentiment.AkShareSentimentAdapter
    )


def test_historical_policy_retains_only_dated_notices_and_reports_partial_results() -> (
    None
):
    service = policy.AkSharePolicyAdapter()

    def notices(**kwargs: object) -> list[dict[str, object]]:
        audit = kwargs["diagnostics"]
        assert isinstance(audit, list)
        audit.extend([{"status": "provider_unavailable"}, {"status": "available"}])
        return [
            {"公告时间": "2026-08-25"},
            {"公告时间": "2026-08-24"},
            {"公告时间": "未知"},
            {"公告时间": "2026-09-25"},
        ]

    with (
        patch.object(service.catalyst, "get_regulatory_signals", side_effect=notices),
        patch.object(service.catalyst, "get_policy_signals") as live,
    ):
        result = service.get_policy_snapshot(
            theme="创新药", as_of_date=date(2026, 9, 24)
        )
    live.assert_not_called()
    assert result["regulatory_signals"] == [{"公告时间": "2026-08-25"}]
    assert result["policy_query_status"] == "partial"
    assert result["availability"] == "available"


def test_historical_sentiment_omits_hot_ranks() -> None:
    sdk = Mock()
    sdk.stock_news_em.return_value = pd.DataFrame(
        {"发布时间": ["20260924", "2026/09/25", "未披露"]}
    )
    with patch.object(sentiment, "ak", sdk):
        result = sentiment.AkShareSentimentAdapter().get_sentiment_snapshot(
            symbol="002371", as_of_date=date(2026, 9, 24)
        )
    assert result["news_samples"] == [{"发布时间": "20260924"}]
    assert [call[0] for call in sdk.method_calls] == ["stock_news_em"]


def test_digest_retains_keyword_and_symbol_order_on_frequency_ties() -> None:
    result = catalyst.AkShareCatalystAdapter().build_catalyst_digest(
        theme="工业",
        constituents=[],
        catalyst_samples=[
            {
                "symbol": "000001",
                "recent_reports": [
                    {"报告名称": "订单"},
                    {"报告名称": "算力"},
                    {"报告名称": "出海"},
                ],
            }
        ],
        theme_news=[
            {"symbol": "600000", "summary": "订单"},
            {"symbol": "000001", "summary": "算力"},
        ],
    )
    assert result["catalyst_keywords"] == ["订单", "算力"]
    assert result["representative_symbols"] == ["600000", "000001"]
    assert result["report_count"] == 2
