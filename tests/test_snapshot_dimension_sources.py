from collections.abc import Callable
from datetime import date, timedelta
from typing import cast
from unittest.mock import patch

import akshare as ak
import pandas as pd

from domain_packs.finance_ashare.skills.fundamental_snapshot.skill import (
    FundamentalSnapshotSkill,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot import skill
from research_system.adapters.akshare.sector import AkShareSectorAdapter


def test_historical_peers_keep_blank_fixed_profile_without_live_sources() -> None:
    source = skill.PeersSnapshotSkill()
    with (
        patch.object(
            FundamentalSnapshotSkill,
            "run",
            return_value={
                "facts": {"info": {"股票简称": "后来的名称", "industry": "银行"}}
            },
        ),
        patch.object(source, "_industry_context", return_value={"industry": "旧行业"}),
        patch(
            "research_system.market_data.fixed_pit_inputs.fixed_historical_profile",
            return_value={"data": {}},
        ),
        patch.object(skill, "fetch_global_peer_comparison") as global_peers,
        patch.object(AkShareSectorAdapter, "get_sector_snapshot") as sector,
        patch.object(source, "_safe_browser") as browser,
        patch.object(source, "_safe_search") as search,
    ):
        result = source._collect(
            symbol="600000", query="历史回放", as_of_date=date(2025, 8, 7)
        )
    for provider in (global_peers, sector, browser, search):
        provider.assert_not_called()
    assert cast(dict[str, object], result["comparison"])["self_only"] == [
        {"symbol": "600000", "name": ""}
    ]
    assert (
        cast(dict[str, object], result["global_peer_comparison"])["conclusion_status"]
        == "historical_unavailable"
    )
    assert result["data_gap"] == ["peer_group_missing"]


def test_domestic_peer_limit_and_annual_roe_are_independent_of_most_recent_quarter() -> (
    None
):
    peers: list[dict[str, object]] = [{"symbol": str(600000 + i)} for i in range(6)]
    table = pd.DataFrame(
        [
            {"REPORT_DATE_NAME": "2024年报", "ROEJQ": "0.00"},
            {"REPORT_DATE_NAME": "2025一季报", "ROEJQ": 9},
        ]
    )
    with patch.object(
        ak, "stock_financial_analysis_indicator_em", return_value=table, create=True
    ) as read:
        enriched, comparison, trace = skill.PeersSnapshotSkill._enrich_local_peer_roe(
            target_symbol="000001", peers=peers
        )
    assert read.call_count == 6
    assert [item.kwargs["symbol"] for item in read.call_args_list] == [
        "000001.SZ",
        *(str(600000 + i) + ".SH" for i in range(5)),
    ]
    assert comparison["peer_average"] == 0.0
    assert comparison["peer_count"] == 5
    assert enriched[5]["roe_status"] == "not_requested_outside_top5"
    assert len(trace) == 6
    assert "roe" not in peers[0]


def test_futures_keep_history_and_mark_incomplete_observations() -> None:
    day = date(2025, 3, 31)
    frame = pd.DataFrame(
        [
            {"date": str(day + timedelta(days=1)), "close": 15},
            {"date": str(day), "close": 11},
            {"date": "invalid", "close": 10},
            {"date": str(day - timedelta(days=180)), "close": 10},
            {"date": str(day - timedelta(days=181)), "close": 8},
        ]
    )
    trace: list[dict[str, object]] = []
    with patch.object(ak, "futures_main_sina", return_value=frame, create=True):
        rows = skill.FuturesSnapshotSkill._futures_rows(
            (("铜", "CU0"),), as_of_date=day, window_days=180, diagnostics=trace
        )
    assert rows[0]["price_history_60d"] == [10.0, 11.0]
    assert rows[0]["trend_pct_60d"] == 10.0
    assert trace[0]["status"] == "parse_failed"
    assert trace[0]["in_window_count"] == 2
    assert trace[0]["unparseable_date_count"] == 1
    assert trace[0]["bounded_query_completed"] is False


def test_historical_governance_preserves_partial_coverage_when_second_table_has_no_code_column() -> (
    None
):
    day = date(2025, 3, 31)
    with (
        patch.object(
            ak,
            "stock_gpzy_pledge_ratio_em",
            create=True,
            return_value=pd.DataFrame(
                [
                    {"股票代码": "600000", "质押日期": "2025-03-31"},
                    {"股票代码": "600000", "质押日期": "2025-04-01"},
                ]
            ),
        ),
        patch.object(
            ak,
            "stock_ggcg_em",
            create=True,
            return_value=pd.DataFrame([{"统计日期": "2025-03-31"}]),
        ),
    ):
        result = skill.GovernanceSnapshotSkill._structured_governance(
            "600000", as_of_date=day
        )
    assert result["observation_status"] == "partially_verified_non_empty"
    assert result["company_pledge_statistics"] == [
        {"股票代码": "600000", "质押日期": "2025-03-31"}
    ]
    assert result["source_coverage"] == {
        "company_pledge_statistics": "available",
        "insider_trades_1y": "parse_failed",
    }


def test_priority_futures_rejects_inventory_only_data_on_lower_priority_price_miss() -> (
    None
):
    def choose(
        dimension: str, ticker: str, fallback: Callable[[], object], **kwargs: object
    ) -> dict[str, object]:
        fallback()
        return {
            "data": {"inventory_status": "unknown"},
            "_source": {"source_id": "sina"},
            "_wave_timing": {"calls": 1},
        }

    source = skill.FuturesSnapshotSkill()
    with (
        patch.object(
            source,
            "_collect",
            return_value={"availability": "data_gap", "inventory": {"amount": 12}},
        ),
        patch(
            "domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority.run_preferred_dimension",
            side_effect=choose,
        ),
    ):
        result = source._collect_with_priority(
            query="期货", symbol="600000", as_of_date=date(2025, 3, 31), dependencies={}
        )
    assert result["availability"] == "data_gap"
    assert "inventory" not in result
    assert result["_wave_timing"] == {"calls": 1}
