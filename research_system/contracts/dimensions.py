"""Ordered UZI acquisition dimensions and their public snapshot names."""

from collections.abc import Mapping
from types import MappingProxyType

# The order is part of every frozen contract. Report-derived dimensions are excluded.
SNAPSHOT_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "0_basic": "market",
        "1_financials": "fundamental",
        "2_kline": "kline",
        "3_macro": "macro",
        "4_peers": "peers",
        "5_chain": "chain",
        "6_research": "research",
        "7_industry": "industry",
        "8_materials": "materials",
        "9_futures": "futures",
        "10_valuation": "valuation",
        "11_governance": "governance",
        "12_capital_flow": "capital_flow",
        "13_policy": "policy",
        "14_moat": "moat",
        "15_events": "events",
        "16_lhb": "lhb",
        "17_sentiment": "sentiment",
        "18_trap": "trap",
        "19_contests": "contests",
        "6_fund_holders": "fund_holders",
        "similar_stocks": "similar_stocks",
    }
)
ACQUISITION_DIMENSIONS = tuple(SNAPSHOT_TYPES)
