from __future__ import annotations

from unittest.mock import Mock

import pytest

from domain_packs.finance_ashare.tools.snapshots.cache import SnapshotResults


def _batch(load: Mock, save: Mock, events: list[dict[str, object]]) -> SnapshotResults:
    return SnapshotResults(
        total=2,
        cache_root=None,
        profile="lite",
        fixed_symbols={"fixed"},
        bind_failure=lambda row: dict(row, bound=True),
        progress=events.append,
        native=lambda kind: kind != "custom",
        resume=lambda kind: kind == "industry",
        load=load,
        save=save,
    )


@pytest.mark.parametrize(
    ("symbol", "kind"),
    [
        ("fixed", "industry"),
        ("fixed", "custom"),
        ("live", "market"),
        ("live", "similar_stocks"),
        ("live", "fund_holders"),
    ],
)
def test_uncached_dimensions_skip_reads_and_writes(symbol: str, kind: str) -> None:
    load, save = Mock(), Mock()
    events: list[dict[str, object]] = []
    batch = _batch(load, save, events)
    assert not batch.reuse(1, symbol, kind)
    source: dict[str, object] = {"symbol": "provider"}
    batch.store(1, symbol, kind, source)
    load.assert_not_called()
    save.assert_not_called()
    assert batch.rows == {
        1: {"symbol": "provider" if kind == "custom" else symbol, "bound": True}
    }
    assert source == {"symbol": "provider"}
    assert events == [
        {"phase": "completed", "snapshot_type": kind, "completed": 1, "total": 2}
    ]


def test_progress_counts_reused_and_fetched_dimensions_in_order() -> None:
    load, save = Mock(side_effect=[{"symbol": "stored"}, None]), Mock()
    events: list[dict[str, object]] = []
    batch = _batch(load, save, events)
    assert batch.reuse(2, "live", "industry")
    assert not batch.reuse(3, "live", "custom")
    batch.emit_progress("collecting", "custom")
    batch.store(3, "live", "custom", {"symbol": "provider"})
    assert [call.kwargs["allow_expired"] for call in load.call_args_list] == [
        True,
        False,
    ]
    assert batch.rows[2] == {"symbol": "stored"}
    save.assert_called_once_with(
        cache_root=None,
        snapshot_type="custom",
        target="live",
        profile="lite",
        snapshot={"symbol": "provider", "bound": True},
    )
    assert [(event["phase"], event["completed"]) for event in events] == [
        ("cache_hit", 1),
        ("collecting", 1),
        ("completed", 2),
    ]
