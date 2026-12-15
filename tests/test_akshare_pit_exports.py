"""Local checks for the CNINFO and Eastmoney historical contracts."""

from datetime import date
from unittest.mock import Mock, call, patch

import pandas as pd
import pytest

from research_system.adapters.akshare import pit_context
from research_system.adapters.vendors.akshare_pit_context_adapter import (
    AkSharePitContextAdapter,
)


def test_native_source_and_skill_use_the_same_adapter() -> None:
    assert AkSharePitContextAdapter is pit_context.AkSharePitContextAdapter


def test_first_classification_on_equal_dates_and_dated_table_search() -> None:
    sdk = Mock()
    sdk.stock_industry_change_cninfo.return_value = pd.DataFrame(
        [
            {"分类标准": "证监会行业分类", "行业大类": name, "变更日期": day}
            for name, day in [("银行", "2026/03/31"), ("电子", "20260331"), ("汽车", "2026-04-03")]
        ]
    )
    bank = pd.DataFrame([{"行业名称": "银、行", "静态市盈率-加权平均": 0, "净利润-静态": 25}])
    sdk.stock_industry_pe_ratio_cninfo.side_effect = [pd.DataFrame(), bank, bank]
    with patch.object(pit_context, "ak", sdk):
        facts = AkSharePitContextAdapter().get_industry_snapshot(
            symbol="600036", as_of_date=date(2026, 4, 2)
        )
    assert facts["industry"] == "银行"
    assert facts["industry_pe"] == 0
    assert sdk.stock_industry_pe_ratio_cninfo.call_args_list == [
        call(symbol="证监会行业分类", date=day) for day in ("20260402", "20260401", "20250402")
    ]


@pytest.mark.parametrize(
    ("day", "period", "published"),
    [
        (date(2026, 8, 15), "2025-12-31", "2026-04-30"),
        (date(2026, 8, 16), "2026-06-30", "2026-08-16"),
        (date(2026, 8, 30), "2026-06-30", "2026-08-16"),
    ],
)
def test_disclosure_keeps_earliest_visible_full_report(
    day: date, period: str, published: str
) -> None:
    sdk = Mock()
    sdk.stock_zygc_em.return_value = pd.DataFrame(
        [
            {"报告日期": end, "分类类型": "按产品分类", "主营构成": "产品", "收入比例": "75%"}
            for end in ["2025-12-31", "2026-06-30"]
        ]
    )
    sdk.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame(
        [
            {"公告时间": "2026-08-14", "公告标题": "2026年半年度报告摘要"},
            {"公告时间": "2026-08-15", "公告标题": "取消2026年半年度报告"},
            {"公告时间": "2026-08-20", "公告标题": "2026年半年度报告（修订版）"},
            {"公告时间": "2026-08-16", "公告标题": "2026年<em>半年度报告</em>"},
        ]
    )
    with patch.object(pit_context, "ak", sdk):
        facts = AkSharePitContextAdapter().get_chain_snapshot(
            symbol="830001", as_of_date=day, industry_context={"industry": "电子"}
        )
    sdk.stock_zygc_em.assert_called_once_with(symbol="BJ830001")
    assert facts["report_date"] == period
    assert facts["published_at"] == published
    assert facts["data_gap"] == []
