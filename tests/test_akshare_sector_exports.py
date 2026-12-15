from unittest.mock import Mock, patch

import pandas as pd

from research_system.adapters.akshare import sector
from research_system.adapters.vendors import akshare_sector_adapter


def test_sector_export_identity() -> None:
    assert sector.AkShareSectorAdapter is akshare_sector_adapter.AkShareSectorAdapter


def test_empty_primary_catalogue_keeps_first_name_and_isolated_matches() -> None:
    sdk = Mock()
    sdk.stock_board_concept_name_em.return_value = pd.DataFrame()
    sdk.stock_board_industry_name_em.return_value = pd.DataFrame()
    sdk.stock_board_concept_name_ths.return_value = pd.DataFrame(
        [{"name": "人工智能", "code": "11"}, {"name": "人工智能", "code": "12"}]
    )
    sdk.stock_board_industry_name_ths.return_value = pd.DataFrame()
    adapter = sector.AkShareSectorAdapter()
    with (
        patch.object(sector, "ak", sdk),
        patch.object(sector.AkShareSectorAdapter, "_candidate_cache", None),
    ):
        first = adapter.resolve_sector(query="帮我看看人工智能板块")
        first["sector_code"] = "replaced"
        second = adapter.resolve_sector(query="人工智能")
    assert second["sector_code"] == "11"
    assert second["catalog_source"] == "ths"
    assert [call[0] for call in sdk.method_calls] == [
        "stock_board_concept_name_em",
        "stock_board_industry_name_em",
        "stock_board_concept_name_ths",
        "stock_board_industry_name_ths",
    ]


def test_cached_snapshot_preserves_metric_precedence_and_original_history() -> None:
    sdk = Mock()
    sdk.stock_board_industry_spot_em.return_value = pd.DataFrame(
        [{"item": "最新价", "value": 0, "值": 15}]
    )
    sdk.stock_board_industry_hist_em.return_value = pd.DataFrame(
        [{"日期": "20260923", "收盘": 10}]
    )
    sdk.stock_board_industry_cons_em.return_value = pd.DataFrame()
    adapter = sector.AkShareSectorAdapter()
    with (
        patch.object(sector, "ak", sdk),
        patch.object(sector.AkShareSectorAdapter, "_snapshot_cache", {}),
    ):
        first = adapter.get_sector_snapshot(
            query="银行", sector_name="银行", sector_type="industry"
        )
        assert first["spot"] == {"latest": 0}
        history = first["latest_hist"]
        assert isinstance(history, dict)
        history["close"] = 99
        second = adapter.get_sector_snapshot(
            query="银行板块", sector_name="银行", sector_type="industry"
        )
    assert second["query"] == "银行板块"
    stored = second["latest_hist"]
    assert isinstance(stored, dict)
    assert stored["close"] == 10
    sdk.stock_board_industry_hist_em.assert_called_once()
