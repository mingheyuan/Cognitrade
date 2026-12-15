from __future__ import annotations

from collections.abc import Iterable

from domain_packs.finance_ashare.tools.security_master import AShareSecurityMaster
from domain_packs.finance_ashare.tools.snapshots.router import (
    parse_constituent_symbols,
    parse_constituents,
    select_candidates,
    select_symbol_types,
)


class _SecurityMaster(AShareSecurityMaster):
    def candidate_universe(
        self, *, limit: int, supplied_symbols: Iterable[object] = ()
    ) -> list[dict[str, object]]:
        symbols = list(supplied_symbols)
        return [{"symbol": s} for s in (symbols or ["X", "Y"])[:limit]]


def test_duplicated_constituents_are_retained_but_collected_only_once() -> None:
    rows = parse_constituents(
        {
            "facts": {
                "top_constituents": [
                    {"code": "A", "name": "One", "成交额": 32},
                    {"symbol": "B", "latest_price": 6},
                    {"symbol": "A"},
                ]
            }
        }
    )
    assert parse_constituent_symbols(rows) == ["A", "B"]
    universe = select_candidates(
        intent="stock_screen",
        symbols=["Z"],
        constituents=rows,
        candidate_pool_size=3,
        security_master=None,
    )
    assert universe.source == "sector_constituents"
    assert universe.symbols == ["A", "B"]
    assert len(universe.rows) == 3
    assert universe.rows[0]["amount"] == 32
    assert universe.rows[1]["latest_price"] == 6


def test_sector_research_keeps_all_constituents_independent_of_screen_limit() -> None:
    universe = select_candidates(
        intent="sector_research",
        symbols=[],
        constituents=[{"symbol": "A"}, {"symbol": "B"}],
        candidate_pool_size=1,
        security_master=None,
    )
    assert universe.symbols == ["A", "B"]
    assert select_symbol_types("sector_research", ["market"], {"market": 1}) == []


def test_live_candidate_source_and_screen_limit() -> None:
    master = _SecurityMaster()
    ranked = select_candidates(
        intent="stock_screen",
        symbols=[],
        constituents=[],
        candidate_pool_size=0,
        security_master=master,
    )
    assert ranked.symbols == ["X"]
    assert ranked.source == "ashare_liquidity_ranked"
    supplied = select_candidates(
        intent="stock_screen",
        symbols=["A", "B"],
        constituents=[],
        candidate_pool_size=1,
        security_master=master,
    )
    assert supplied.symbols == ["A"]
    assert supplied.source == "structured_symbols"


def test_screen_enrichment_does_not_replace_base_types() -> None:
    skills = {"market": 1, "notice": 1, "industry": 1}
    assert select_symbol_types("stock_screen", ["industry"], skills) == [
        "market",
        "fundamental",
        "notice",
    ]
    assert select_symbol_types("stock_screen", ["notice", "market"], skills) == [
        "market",
        "notice",
    ]
    assert select_symbol_types("stock_check", ["industry", "market"], skills) == [
        "industry",
        "market",
    ]
