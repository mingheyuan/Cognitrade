from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from research_system.adapters.akshare import capital_flow, lhb
from research_system.adapters.vendors import (
    akshare_capital_flow_adapter,
    akshare_lhb_adapter,
)


def test_original_signal_exports() -> None:
    assert akshare_lhb_adapter.AkShareLHBAdapter is lhb.AkShareLHBAdapter
    assert (
        akshare_capital_flow_adapter.AkShareCapitalFlowAdapter
        is capital_flow.AkShareCapitalFlowAdapter
    )


def test_flow_uses_the_exchange_and_ignores_an_undated_observation_at_cutoff() -> None:
    sdk = Mock()
    sdk.stock_individual_fund_flow.return_value = pd.DataFrame(
        [
            {"日期": "2026/09/22", "主力净流入": 0},
            {"日期": "2026-09-25", "主力净流入": 100},
            {"日期": "未披露", "主力净流入": 20},
        ]
    )
    with patch.object(capital_flow, "ak", sdk):
        result = capital_flow.AkShareCapitalFlowAdapter().get_capital_flow_snapshot(
            symbol="600000.SH", as_of_date=date(2026, 9, 24)
        )
    assert result["recent_flows"] == [{"日期": "2026/09/22", "主力净流入": 0}]
    sdk.stock_individual_fund_flow.assert_called_once_with(stock="600000", market="sh")
    sdk.stock_main_fund_flow.assert_not_called()


def test_distinct_listing_days_keep_both_reported_sides() -> None:
    sdk = Mock()
    sdk.stock_lhb_stock_detail_date_em.return_value = pd.DataFrame(
        {"交易日": ["20260922", "2026/09/22", "20260925"]}
    )
    sdk.stock_lhb_stock_detail_em.return_value = pd.DataFrame(
        [{"交易营业部名称": "机构专用", "买入金额": 25, "卖出金额": 15}]
    )
    with patch.object(lhb, "ak", sdk):
        result = lhb.AkShareLHBAdapter().get_lhb_snapshot(
            symbol="SH600000", as_of_date=date(2026, 9, 24)
        )
    assert result["lhb_count_30d"] == 1
    assert result["observation_status"] == "verified_non_empty"
    assert [c.kwargs["flag"] for c in sdk.stock_lhb_stock_detail_em.call_args_list] == [
        "买入",
        "卖出",
    ]
    sdk.stock_lhb_stock_statistic_em.assert_not_called()
