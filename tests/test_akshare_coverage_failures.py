"""Local boundary examples for partial AKShare source coverage."""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from research_system.adapters.akshare import queries
from research_system.adapters.vendors import akshare_catalyst_adapter as catalyst
from research_system.adapters.vendors import akshare_lhb_adapter as lhb
from research_system.adapters.vendors import akshare_pit_context_adapter as pit
from research_system.adapters.vendors import akshare_sector_adapter as sector
from research_system.adapters.vendors import akshare_utils


@pytest.mark.parametrize(
    "failure",
    [ConnectionError("private upstream"), ValueError("schema private upstream")],
)
def test_composition_failure_keeps_external_error_type(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    sdk = Mock()
    sdk.stock_zygc_em.side_effect = failure
    with patch.object(pit, "ak", sdk):
        result = pit.AkSharePitContextAdapter().get_chain_snapshot(
            symbol="000001", as_of_date=date(2026, 9, 24)
        )
    assert result["availability"] == "data_gap"
    assert result["_source_trace"] == [
        {
            "source_id": "em_data.stock_zygc",
            "status": "provider_unavailable",
            "error_type": type(failure).__name__,
        }
    ]
    assert "akshare.business_composition failed" in caplog.text
    assert "private upstream" not in repr(result) + caplog.text


def test_sector_catalogue_does_not_mix_sources_after_one_response() -> None:
    sdk = Mock()
    sdk.stock_board_concept_name_em.side_effect = TimeoutError()
    sdk.stock_board_industry_name_em.return_value = pd.DataFrame(
        [{"板块名称": "银行", "板块代码": "BK0001"}]
    )
    with (
        patch.object(sector, "ak", sdk),
        patch.object(queries, "sleep"),
        patch.object(sector.AkShareSectorAdapter, "_candidate_cache", None),
    ):
        result = sector.AkShareSectorAdapter().resolve_sector(query="银行")
    assert result["sector_name"] == "银行"
    assert result["catalog_source"] == "em"
    assert sdk.stock_board_concept_name_em.call_count == 3
    sdk.stock_board_concept_name_ths.assert_not_called()
    sdk.stock_board_industry_name_ths.assert_not_called()


def test_one_unreachable_symbol_leaves_the_next_news_reachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk = Mock()
    sdk.stock_news_main_cx.side_effect = TimeoutError()
    sdk.stock_news_em.side_effect = [
        ConnectionError(),
        ConnectionError(),
        pd.DataFrame([{"新闻标题": "银行新通知", "新闻链接": "example"}]),
    ]
    with (
        patch.object(catalyst, "ak", sdk),
        patch.object(queries, "sleep"),
        patch.object(akshare_utils, "sleep"),
    ):
        items = catalyst.AkShareCatalystAdapter().get_theme_news(
            theme="银行", constituents=[{"code": "000001"}, {"code": "600000"}]
        )
    assert [item["symbol"] for item in items] == ["600000"]
    assert "akshare.symbol_news failed" in caplog.text
    assert sdk.stock_news_em.call_count == 3


def test_partial_seat_coverage_retains_the_original_failed_side(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk = Mock()
    sdk.stock_lhb_stock_detail_date_em.return_value = pd.DataFrame(
        [{"交易日": "20260924"}]
    )
    sdk.stock_lhb_stock_detail_em.side_effect = [
        TimeoutError("private upstream"),
        TimeoutError("private upstream"),
        pd.DataFrame([{"营业部名称": "机构专用", "卖出金额": 4}]),
    ]
    with patch.object(lhb, "ak", sdk), patch.object(akshare_utils, "sleep"):
        result = lhb.AkShareLHBAdapter().get_lhb_snapshot(
            symbol="000001", as_of_date=date(2026, 9, 24)
        )
    assert result["observation_status"] == "partial_non_empty"
    coverage = result["lhb_query_coverage"]
    assert coverage["failed_listing_dates"] == [
        {"date": "20260924", "side": "0", "error_type": "TimeoutError"}
    ]
    assert coverage["seat_queries_complete"] is False
    assert "private upstream" not in repr(result) + caplog.text
