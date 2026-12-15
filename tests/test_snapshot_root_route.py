from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.router import (
    Cancellation,
    RootRoute,
    select_symbol_workers,
)


class _Runtime:
    def __init__(self, reverse: bool, fail: bool) -> None:
        self.calls: list[tuple[str, int, bool]] = []
        self.second = Event()
        self.reverse = reverse
        self.fail = fail

    @contextmanager
    def parallel_symbol_collection_scope(
        self, *, options: dict[str, object], cancellation: Cancellation | None
    ) -> Iterator[dict[str, object]]:
        yield options

    def collect_symbol(
        self, *, ticker: str, max_workers: int, resume: bool, options: dict[str, object]
    ) -> dict[str, object]:
        self.calls.append((ticker, max_workers, resume))
        if ticker == "A" and self.reverse:
            assert self.second.wait(3)
        if ticker == "A" and self.fail:
            raise ValueError("parse fixture failure")
        self.second.set()
        return {"dimensions": {"0_basic": {"data": {"price": 17}}}}


def _route(
    runtime: _Runtime, mode: str, stop: Event, events: list[dict[str, object]]
) -> RootRoute:
    return RootRoute(
        runtime=runtime,
        query="test",
        mode=mode,
        no_resume=True,
        fetch_workers=6,
        symbol_types=["market", "notice"],
        native_types=["market"],
        cancellation=stop,
        progress=events.append,
        collect_host=lambda symbol, kind: {"symbol": symbol, "snapshot_type": kind},
    )


@pytest.mark.parametrize(
    ("limit", "symbols", "expected"), [(None, 9, 5), (33, 4, 4), (2, 10, 2), (0, 3, 1)]
)
def test_worker_cap(limit: int | None, symbols: int, expected: int) -> None:
    assert select_symbol_workers(limit, symbols) == expected


@pytest.mark.parametrize(
    ("mode", "resume"), [("single", False), ("skill", False), ("multi", True)]
)
def test_projection_order_is_independent_of_completion(mode: str, resume: bool) -> None:
    events: list[dict[str, object]] = []
    runtime = _Runtime(reverse=True, fail=False)
    results = _route(runtime, mode, Event(), events).collect(["A", "B"], 2, {})
    assert [(row["symbol"], row["snapshot_type"]) for row in results] == [
        ("A", "market"),
        ("A", "notice"),
        ("B", "market"),
        ("B", "notice"),
    ]
    assert sorted(runtime.calls) == [("A", 6, resume), ("B", 6, resume)]
    assert [e["completed"] for e in events if e["phase"] == "completed"] == [1, 2, 3, 4]
    assert all(e["total"] == 4 for e in events)


def test_multi_failure_keeps_other_symbols_and_host_snapshots() -> None:
    runtime = _Runtime(reverse=False, fail=True)
    rows: list[dict[str, Any]] = _route(runtime, "multi", Event(), []).collect(
        ["A", "B"], 1, {}
    )
    assert rows[0]["facts"]["_uzi_symbol_route_failed"] is True
    assert rows[1]["snapshot_type"] == "notice"
    assert rows[2]["facts"]["price"] == 17


def test_precancelled_route_does_not_submit_work() -> None:
    stop = Event()
    stop.set()
    runtime = _Runtime(reverse=False, fail=False)
    assert _route(runtime, "single", stop, []).collect(["A", "B"], 2, {}) == []
    assert not runtime.calls
