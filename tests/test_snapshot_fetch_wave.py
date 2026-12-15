from __future__ import annotations

from concurrent.futures import Future
from threading import Event
from typing import Literal
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.tools.snapshots import router
from domain_packs.finance_ashare.tools.snapshots.router import FetchWave, SnapshotTask


def _wave(
    operation: Literal["snapshots.fetch", "snapshots.skill"],
    cancel: Event | None,
    results: dict[int, dict[str, object]],
) -> FetchWave:
    def save(index: int, symbol: str, kind: str, row: dict[str, object]) -> None:
        assert index not in results
        results[index] = row

    return FetchWave(
        query="fixture",
        timeout_seconds=180,
        fetcher_timeout=lambda kind: 90,
        on_timeout=lambda task, seconds: {"timeout": seconds, "symbol": task.symbol},
        store=save,
        operation=operation,
        cancellation=cancel,
    )


@pytest.mark.parametrize("operation", ["snapshots.fetch", "snapshots.skill"])
@pytest.mark.parametrize("expired", [False, True])
def test_result_failure_and_source_timeout_are_independent(
    operation: Literal["snapshots.fetch", "snapshots.skill"],
    expired: bool,
) -> None:
    results: dict[int, dict[str, object]] = {}
    wave = _wave(operation, None, results)
    futures: dict[Future[dict[str, object]], SnapshotTask] = {}
    failure = ValueError("parse failed")
    for i, name in enumerate(["a", "b", "c"]):
        future: Future[dict[str, object]] = Future()
        if i == 0:
            future.set_result({"event": "kept"})
        elif i == 1:
            future.set_exception(failure)
        else:
            future.set_exception(TimeoutError("source"))
        futures[future] = SnapshotTask(
            i, name, "policy" if operation == "snapshots.fetch" else "similar_stocks"
        )
    with patch.object(router, "record_runtime_failure") as record:
        if expired:
            with patch.object(router, "as_completed", side_effect=TimeoutError("wave")):
                wave.collect_results(futures, results)
        else:
            wave.collect_results(futures, results)
    event = operation + "_after_deadline" if expired else operation
    record.assert_called_once_with(event, failure)
    assert results[0] == {"event": "kept"}
    assert results[1]["degrade_reason"] == "ValueError: parse_failed"
    assert results[2] == {"timeout": 90, "symbol": "c"}


def test_expired_wave_cancels_pending_task_without_republishing_finished_rows() -> None:
    done: Future[dict[str, object]] = Future()
    done.set_result({"ready": True})
    waiting: Future[dict[str, object]] = Future()
    results: dict[int, dict[str, object]] = {}
    wave = _wave("snapshots.fetch", None, results)
    futures = {
        done: SnapshotTask(0, "a", "events"),
        waiting: SnapshotTask(1, "b", "events"),
    }
    with patch.object(router, "as_completed", return_value=iter([done])):
        wave.collect_results(futures, results)
    with patch.object(router, "as_completed", side_effect=TimeoutError("wave")):
        wave.collect_results(futures, results)
    assert waiting.cancelled()
    assert results == {0: {"ready": True}, 1: {"timeout": 180, "symbol": "b"}}


def test_cancellation_stops_pending_submissions_at_next_completion() -> None:
    done: Future[dict[str, object]] = Future()
    done.set_result({"ready": True})
    waiting: Future[dict[str, object]] = Future()
    stop = Event()
    stop.set()
    results: dict[int, dict[str, object]] = {}
    _wave("snapshots.fetch", stop, results).collect_results(
        {done: SnapshotTask(0, "a", "events"), waiting: SnapshotTask(1, "b", "events")},
        results,
    )
    assert waiting.cancelled()
    assert results == {}
