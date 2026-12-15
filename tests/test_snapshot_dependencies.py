from __future__ import annotations

from datetime import date

import pytest

from domain_packs.finance_ashare.tools.snapshots.pit import SnapshotDependencies

_DAY = date(2026, 11, 9)


def _snapshot(context: dict[str, object]) -> dict[str, object]:
    return {
        "facts": {
            "_uzi_raw_result": {"ticker": " 600000.SH ", "data": {"industry": "bank"}}
        },
        "historical_reconstruction": context,
    }


@pytest.mark.parametrize(
    ("safe", "day", "accepted"),
    [
        (True, "2026-11-09", True),
        (True, "2026-11-08", False),
        (False, "2026-11-09", False),
    ],
)
def test_historical_inputs_require_safe_matching_context(
    safe: bool, day: str, accepted: bool
) -> None:
    context: dict[str, object] = {
        "safe": safe,
        "requested_as_of_date": day,
        "sources": ["archive"],
    }
    row = _snapshot(context)
    dependencies = SnapshotDependencies.from_snapshots(
        {"600000": row}, None, None, _DAY
    )
    assert dependencies.invocation_symbol("600000") == "600000.SH"
    resolved = dependencies.for_futures("600000", row, native=True)
    assert resolved is not None
    for key in ("0_basic", "8_materials"):
        assert ("_pit_context" in resolved[key]) is accepted
    if accepted:
        assert resolved["8_materials"]["_pit_context"] == context
        assert resolved["8_materials"]["_pit_context"] is not context
        assert resolved["0_basic"]["_pit_context"] is not context


def test_fixed_revisions_are_isolated_for_each_consumer() -> None:
    raw: dict[str, object] = {"ticker": "600000.SH", "data": {"keys": [1]}}
    bindings = {"600000": raw}
    dependencies = SnapshotDependencies.from_snapshots({}, bindings, bindings, None)
    one = dependencies.for_futures("600000", None, native=True)
    two = dependencies.for_futures("600000", None, native=True)
    assert one is not None and two is not None
    for key in ("0_basic", "8_materials"):
        assert one[key] == two[key] == raw
        assert one[key]["data"] is not two[key]["data"]
        assert one[key]["data"] is not raw["data"]


def test_absent_raw_materials_block_only_fixed_invocations() -> None:
    basic: dict[str, object] = {"ticker": "600000.SH", "data": {"industry": "bank"}}
    gap: dict[str, object] = {"quality_status": "data_gap"}
    fixed = SnapshotDependencies.from_snapshots({}, {"600000": basic}, None, None)
    live = SnapshotDependencies.from_snapshots({}, None, None, None)
    assert fixed.for_futures("600000", gap, native=True) is None
    assert live.for_futures("600000", gap, native=True) == {}
    assert live.for_futures("600000", gap, native=False) == {"materials": gap}
    assert live.invocation_symbol("600000") == "600000"
    assert live.for_symbol("600000") is None
