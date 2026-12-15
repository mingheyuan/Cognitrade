from __future__ import annotations

from datetime import UTC, date, datetime

from domain_packs.finance_ashare.tools.snapshots.fetch import (
    parse_basic_industry,
    parse_skill_arguments,
)


class _Live:
    def run(self, *, query: str, symbol: str) -> dict[str, object]:
        return {"query": query, "symbol": symbol}


class _Historical:
    def run(
        self,
        *,
        query: str,
        symbol: str,
        dependencies: dict[str, object],
        as_of_date: date,
        cutoff_at: datetime,
    ) -> dict[str, object]:
        return {
            "query": query,
            "symbol": symbol,
            "as_of_date": as_of_date,
            "cutoff_at": cutoff_at,
            "dependencies": dependencies,
        }


def test_bound_inputs_are_forwarded_only_to_a_skill_that_accepts_them() -> None:
    day = date(2026, 11, 9)
    cutoff = datetime(2026, 11, 9, 8, tzinfo=UTC)
    deps: dict[str, dict[str, object]] = {"0_basic": {"data": {"industry": "bank"}}}
    live = parse_skill_arguments(_Live(), "test", "abc", deps, day, cutoff)
    assert live == {"query": "test", "symbol": "abc"}
    historical = parse_skill_arguments(_Historical(), "test", "abc", deps, day, cutoff)
    assert historical == {
        **live,
        "as_of_date": day,
        "cutoff_at": cutoff,
        "dependencies": deps,
    }
    assert historical["dependencies"] is deps


def test_native_industry_uses_only_the_basic_payload() -> None:
    assert parse_basic_industry(None) is None
    assert (
        parse_basic_industry({"8_materials": {"data": {"industry": "metals"}}}) is None
    )
    assert parse_basic_industry({"0_basic": {"data": {"industry": "  "}}}) is None
    assert parse_basic_industry({"0_basic": {"data": {"industry": " 银行 "}}}) == "银行"
