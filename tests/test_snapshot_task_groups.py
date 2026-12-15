from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from domain_packs.finance_ashare.tools.snapshots.cache import SnapshotResults
from domain_packs.finance_ashare.tools.snapshots.fetch import build_fetcher_failure
from domain_packs.finance_ashare.tools.snapshots.router import (
    FetchWave,
    ScopedTasks,
    SnapshotFuture,
    SnapshotTask,
)


def test_dimension_groups_keep_request_positions() -> None:
    kinds = [
        "futures",
        "industry",
        "fund_holders",
        "materials",
        "market",
        "macro",
        "capital_flow",
    ]
    tasks = [SnapshotTask(i, "a", kind) for i, kind in enumerate(kinds)]
    groups = ScopedTasks.partition(
        tasks, frozenset({"fund_holders"}), frozenset({"7_industry", "12_capital_flow"})
    )
    assert groups.basic == [tasks[4]]
    assert groups.serial == [tasks[1], tasks[6]]
    assert groups.numbered == [tasks[0], tasks[3], tasks[5]]
    assert groups.bonus == [tasks[2]]


def test_one_worker_can_read_its_own_materials_without_blocking_the_queue() -> None:
    tasks = [
        SnapshotTask(0, "a", "futures"),
        SnapshotTask(1, "b", "materials"),
        SnapshotTask(2, "a", "materials"),
        SnapshotTask(3, "b", "futures"),
    ]
    submitted: list[int] = []
    events: list[dict[str, object]] = []
    batch = SnapshotResults(
        total=len(tasks),
        cache_root=None,
        profile=None,
        fixed_symbols={"a", "b"},
        bind_failure=lambda row: row,
        progress=events.append,
        native=lambda kind: True,
        resume=lambda kind: True,
        load=Mock(),
        save=Mock(),
    )

    def submit(
        executor: ThreadPoolExecutor,
        task: SnapshotTask,
        materials: SnapshotFuture | None,
    ) -> SnapshotFuture:
        submitted.append(task.position)

        def collect() -> dict[str, object]:
            row: dict[str, object] = {"symbol": task.symbol}
            if materials is not None:
                row["materials"] = materials.result(timeout=2)["symbol"]
            return row

        return executor.submit(collect)

    wave = FetchWave(
        query="test",
        timeout_seconds=3,
        fetcher_timeout=lambda kind: 3,
        on_timeout=lambda task, seconds: {"timed_out": True},
        store=batch.store,
        operation="snapshots.fetch",
        cancellation=None,
    )
    wave.run(tasks, batch, submit, workers=1, wait_for_sources=True)
    assert submitted == [1, 2, 0, 3]
    assert batch.rows[0] == {"symbol": "a", "materials": "a"}
    assert batch.rows[3] == {"symbol": "b", "materials": "b"}
    assert events[0] == {
        "phase": "collecting",
        "snapshot_type": "futures",
        "completed": 0,
        "total": 4,
    }
    assert [event["completed"] for event in events[1:]] == [1, 2, 3, 4]


def test_sector_policy_failure_keeps_the_absent_stock_symbol() -> None:
    row = build_fetcher_failure(
        query="banks",
        symbol=None,
        snapshot_type="policy",
        exc=ValueError("invalid source"),
    )
    assert row["symbol"] is None
    assert row["quality_status"] == "data_gap"
    assert row["degrade_reason"] == "ValueError: provider_unavailable"


def test_sector_policy_parse_error_has_a_distinct_reason() -> None:
    row = build_fetcher_failure(
        query="banks",
        symbol=None,
        snapshot_type="policy",
        exc=ValueError("parse failed"),
    )
    assert row["symbol"] is None
    assert row["quality_status"] == "data_gap"
    assert row["degrade_reason"] == "ValueError: parse_failed"
