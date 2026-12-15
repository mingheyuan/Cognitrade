"""TuShare market query order and date boundaries with local data frames."""

from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from research_system.adapters.tushare import market
from research_system.adapters.vendors.tushare_market_adapter import TuShareMarketAdapter


def test_native_market_entry_uses_same_adapter() -> None:
    assert market.TuShareMarketAdapter is TuShareMarketAdapter


def test_name_end_inclusive_and_industry_exit_exclusive() -> None:
    client = Mock()
    client.query.return_value = pd.DataFrame()
    client.stock_basic.return_value = pd.DataFrame(
        [{"list_date": "20220101", "name": "当前"}]
    )
    client.fina_indicator.return_value = pd.DataFrame()
    client.daily_basic.return_value = pd.DataFrame(
        [{"trade_date": "20260302", "close": 16.0}]
    )
    client.namechange.return_value = pd.DataFrame(
        [
            {
                "name": "先记录",
                "ann_date": "20260301",
                "start_date": "20260302",
                "end_date": "20260302",
            },
            {"name": "同日重复", "ann_date": "20260301", "start_date": "20260302"},
            {"name": "以后公布", "ann_date": "20260303", "start_date": "20260302"},
        ]
    )
    client.index_member_all.return_value = pd.DataFrame(
        [
            {
                "ts_code": "000002.SZ",
                "l3_name": "退出",
                "in_date": "20260301",
                "out_date": "20260302",
            },
            {"ts_code": "000002.SZ", "l3_name": "有效", "in_date": "20260302"},
            {"ts_code": "000003.SZ", "l3_name": "其他", "in_date": "20260302"},
        ]
    )
    with patch.object(market, "create_tushare_client", return_value=client) as create:
        result = TuShareMarketAdapter("offline").get_market_overview(
            symbol="000002",
            latest_bar={"date": "20260303", "close": 42},
            as_of_date=date(2026, 3, 2),
        )
    create.assert_called_once_with(
        "offline", endpoint=None, timeout=15.0, source_id="tushare"
    )
    assert result["security_name"] == "先记录"
    assert result["industry"] == "有效"
    assert result["spot"] == {}
    assert result["latest_price"] == 16.0
    assert "rt_k" not in [call.args[0] for call in client.query.call_args_list]
