"""Point-in-time and source-selection contracts for AKShare financial statements."""

from datetime import date
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from research_system.adapters.akshare import fundamental
from research_system.adapters.akshare.banking import parse_bank_peers
from research_system.adapters.vendors.akshare_fundamental_adapter import (
    AkShareFundamentalAdapter,
)


def test_legacy_financial_import_is_the_same_adapter() -> None:
    assert AkShareFundamentalAdapter is fundamental.AkShareFundamentalAdapter


@pytest.mark.parametrize(("cutoff", "expected"), [(date(2026, 8, 31), 7), (date(2026, 9, 1), 12)])
def test_historical_bank_uses_publication_day_and_skips_current_peers(
    cutoff: date, expected: int
) -> None:
    sdk = Mock()
    summary = {
        "报告期": "2026-06-30",
        "净资产收益率": "13%",
        "资产负债率": "92%",
        "销售净利率": "0%",
        "营业总收入同比增长率": "13.1%",
        "净利润同比增长率": "7%",
    }
    sdk.stock_financial_abstract_ths.return_value = pd.DataFrame(
        [
            {**summary, "公告日期": "2026-08-31", "净利润": 7},
            {**summary, "公告日期": "2026-09-01", "净利润": 12},
        ]
    )
    sdk.stock_financial_debt_new_ths.return_value = pd.DataFrame(
        [{"metric_name": "deposits_and_deposits", "value": "1.5万亿"}]
    )
    for table in (
        sdk.stock_financial_abstract_new_ths,
        sdk.stock_financial_benefit_new_ths,
        sdk.stock_financial_cash_new_ths,
        sdk.stock_individual_info_em,
        sdk.stock_financial_analysis_indicator,
    ):
        table.return_value = pd.DataFrame()
    sdk.stock_balance_sheet_by_report_em.return_value = pd.DataFrame(
        [{"NOTICE_DATE": "2026-09-02", "TOTAL_DEBT": 0}]
    )
    with patch.object(fundamental, "ak", sdk), patch("requests.get") as http:
        facts = AkShareFundamentalAdapter().get_fundamental_snapshot(symbol="600036", as_of_date=cutoff)
    assert facts["financial_abstract"]["净利润"] == expected
    assert facts["banking_metrics"]["is_bank_like"] is True
    assert facts["banking_metrics"]["deposits_and_deposits"] == 1.5e12
    assert facts["banking_metrics"]["sales_net_interest_ratio"] == 0
    assert facts["bank_peer_comparison"] == {}
    assert facts["data_gap"] == ["individual_info_missing", "balance_sheet_not_published_by_cutoff"]
    sdk.stock_zh_growth_comparison_em.assert_not_called()
    sdk.stock_zh_dupont_comparison_em.assert_not_called()
    http.assert_not_called()


def test_peers_keep_first_matching_code_or_name() -> None:
    peers = parse_bank_peers(
        pd.DataFrame(
            [
                {"代码": "600036", "指标": 0},
                {"简称": "行业平均", "指标": 2},
                {"代码": "600036", "指标": 3},
                {"代码": "行业中值", "指标": 4},
            ]
        ),
        "600036",
    )
    assert peers["target"]["指标"] == 0
    assert peers["industry_average"]["指标"] == 2
    assert peers["industry_median"]["指标"] == 4
