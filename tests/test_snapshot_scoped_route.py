from __future__ import annotations

from datetime import date
from threading import Event
from typing import Unpack

import pytest

from domain_packs.finance_ashare.tools.snapshots.router import (
    ScopedRequest,
    collect_scoped_symbols,
)


def _request(stop: Event, updates: list[dict[str, object]]) -> ScopedRequest:
    return ScopedRequest(
        query="industry",
        symbols=["a", "b"],
        snapshot_types=("industry", "peers"),
        sector=None,
        cancellation=stop,
        cache_root=None,
        research_profile="medium",
        max_workers=1,
        provider_registry=None,
        progress_callback=updates.append,
        as_of_date=None,
        cutoff_at=None,
        fixed_basic_by_symbol={s: {"data": {"name": s}} for s in ["a", "b"]},
        fixed_materials_by_symbol=None,
    )


def test_stock_workers_only_receive_their_own_dependency_and_monotone_totals() -> None:
    updates: list[dict[str, object]] = []
    request = _request(Event(), updates)

    def collect(**kwargs: Unpack[ScopedRequest]) -> list[dict[str, object]]:
        (symbol,) = kwargs["symbols"]
        assert kwargs["fixed_basic_by_symbol"] == {symbol: {"data": {"name": symbol}}}
        assert kwargs["max_workers"] == 6
        progress = kwargs["progress_callback"]
        assert progress is not None
        for count in [1, 1, 2]:
            progress(
                {
                    "completed": count,
                    "total": 2,
                    "phase": "completed",
                    "snapshot_type": "industry",
                }
            )
        return [{"symbol": symbol}]

    rows = collect_scoped_symbols(request, collect, per_symbol_total=2, fetch_workers=6)
    assert rows == [{"symbol": "a"}, {"symbol": "b"}]
    assert request["symbols"] == ["a", "b"]
    assert [event["completed"] for event in updates] == [1, 1, 2, 3, 3, 4]
    assert all(event["total"] == 4 for event in updates)


@pytest.mark.parametrize("day", [None, date(2026, 11, 12)])
def test_cancelled_batch_does_not_publish_inflight_results(day: date | None) -> None:
    stop = Event()
    request = _request(stop, [])
    request["as_of_date"] = day
    request["fixed_basic_by_symbol"] = None

    def collect(**kwargs: Unpack[ScopedRequest]) -> list[dict[str, object]]:
        stop.set()
        return [{"symbol": kwargs["symbols"][0]}]

    assert (
        collect_scoped_symbols(request, collect, per_symbol_total=2, fetch_workers=6)
        == []
    )


def test_scoped_failure_preserves_the_original_error() -> None:
    failure = ValueError("fixture")

    def collect(**kwargs: Unpack[ScopedRequest]) -> list[dict[str, object]]:
        raise failure

    with pytest.raises(ValueError) as caught:
        collect_scoped_symbols(
            _request(Event(), []), collect, per_symbol_total=2, fetch_workers=6
        )
    assert caught.value is failure
