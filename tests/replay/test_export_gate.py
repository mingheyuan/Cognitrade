"""The gate extractor must preserve individual ready slots and reject corrupt copies."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from research_system.market_data.models import MarketDataBundle
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.uzi_gate import (
    evaluate_uzi_collection_gate,
    native_snapshot_usable,
)
from research_system.strategies.database import StrategyDatabase
from tests.market_data.test_pit_core import seed_strict_bundle
from tests.replay.export_gate import export_gate, gate_case


def test_retains_gate_inputs_and_individual_eligible_dimensions(tmp_path: Path) -> None:
    backup = tmp_path / "copy.sqlite3"
    with closing(StrategyDatabase("sqlite:///:memory:")) as database:
        database.create_schema()
        seed_strict_bundle(database)
        with database.session() as session:
            bundle = session.scalars(select(MarketDataBundle)).one()
            case = gate_case(MarketDataRepository(session), bundle.id)
        with (
            closing(database.engine.raw_connection()) as raw,
            closing(sqlite3.connect(backup)) as dest,
        ):
            raw.driver_connection.backup(dest)
    snapshots = {
        key: SimpleNamespace(**value) for key, value in case["snapshots"].items()
    }
    assert len(snapshots) == bundle.expected_dimension_count
    ready = sorted(key for key, row in snapshots.items() if native_snapshot_usable(row))
    assert ready == case["expected"]["ready_slots"]
    assert len(ready) == case["expected"]["ready_count"]
    actual = evaluate_uzi_collection_gate(
        snapshots, profile=case["expected"]["profile"], market=case["market"]
    )
    assert actual["gate_passed"] == case["expected"]["gate_passed"]
    assert actual["critical_count"] == case["expected"]["critical_count"]

    target = tmp_path / "gate.json.gz"
    with pytest.raises(ValueError, match="20 dates"):
        export_gate(backup, [bundle.id], target)
    with closing(sqlite3.connect(backup)) as copy:
        copy.execute(
            "UPDATE market_data_snapshots SET payload_json='{}' WHERE dimension='0_basic'"
        )
        copy.commit()
    with pytest.raises(ValueError, match="Snapshot payload mismatch"):
        export_gate(backup, [bundle.id], target)
    assert not target.exists()
