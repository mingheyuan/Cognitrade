"""Extract UZI gate inputs and stored slot readiness for 20 frozen trading dates."""

from __future__ import annotations

import argparse
import gzip
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from research_system.market_data.contracts import (
    CoverageResult,
    canonical_json,
    is_supported_uzi_contract_version,
)
from research_system.market_data.ingestion import snapshot_content_hash
from research_system.market_data.reference_validation import validate_bundle_reference
from research_system.market_data.repository import MarketDataRepository
from tests.replay.frozen import open_snapshot, write_fixture


def snapshot_input(
    repository: MarketDataRepository, snapshot_id: str
) -> dict[str, Any]:
    snapshot = repository.require_snapshot(snapshot_id)
    points = repository.list_snapshot_series_points(snapshot_id)
    # SQLite stores the UTC instants without their offset. The hash contract requires UTC.
    digest = snapshot_content_hash(
        symbol=snapshot.symbol,
        market=snapshot.market,
        exchange_timezone=snapshot.exchange_timezone,
        dimension=snapshot.dimension,
        contract_version=snapshot.contract_version,
        as_of_date=snapshot.as_of_date,
        status=snapshot.status,
        evidence_grade=snapshot.evidence_grade,
        payload=snapshot.payload_json,
        effective_at=snapshot.effective_at.replace(tzinfo=UTC),
        published_at=snapshot.published_at.replace(tzinfo=UTC),
        source_version=snapshot.source_version,
        source_priority=snapshot.source_priority,
        query_manifest=snapshot.query_manifest_json,
        field_sources=snapshot.field_sources_json,
        series_hashes=[point.content_hash for point in points],
    )
    if digest != snapshot.content_hash:
        raise ValueError(f"Snapshot payload mismatch for {snapshot_id}")
    return {
        "dimension": snapshot.dimension,
        "status": snapshot.status,
        "source_version": snapshot.source_version,
        "payload_json": snapshot.payload_json,
        "validation_json": snapshot.validation_json,
        "query_manifest_json": snapshot.query_manifest_json,
    }


def gate_case(repository: MarketDataRepository, bundle_id: str) -> dict[str, Any]:
    bundle = repository.require_bundle(bundle_id)
    if not is_supported_uzi_contract_version(bundle.contract_version):
        raise ValueError(f"Not a UZI bundle: {bundle_id}")
    # Reference validation stays in SQLite, never following text archive paths in evidence.
    validate_bundle_reference(repository, bundle, known_at=bundle.published_at)
    coverage = CoverageResult.model_validate(bundle.coverage_json)
    items = repository.list_bundle_items(bundle.id)
    ready = [slot.dimension for slot in coverage.dimensions if slot.eligible]
    if not len(ready) == coverage.ready_dimension_count == bundle.ready_dimension_count:
        raise ValueError(f"Slot counts disagree for {bundle_id}")
    snapshots = {}
    for item, slot in zip(items, coverage.dimensions, strict=True):
        if (item.dimension, item.snapshot_id, item.snapshot_content_hash) != (
            slot.dimension,
            slot.snapshot_id,
            slot.content_hash,
        ):
            raise ValueError(f"Coverage mismatch for {bundle_id} {item.dimension}")
        snapshots[item.dimension] = snapshot_input(repository, item.snapshot_id)
    return {
        "bundle_id": bundle_id,
        "manifest_hash": bundle.manifest_hash,
        "as_of_date": bundle.as_of_date.isoformat(),
        "symbol": bundle.symbol,
        "market": bundle.market,
        "contract_version": bundle.contract_version,
        "snapshots": snapshots,
        "expected": {
            "ready_slots": sorted(ready),
            "ready_count": bundle.ready_dimension_count,
            "profile": coverage.uzi_integrity["profile"],
            "gate_passed": coverage.uzi_integrity["gate_passed"],
            "critical_count": coverage.uzi_integrity["critical_count"],
        },
    }


def export_gate(backup: Path, bundle_ids: list[str], output: Path) -> None:
    engine = create_engine(
        "sqlite://", creator=partial(open_snapshot, backup), poolclass=NullPool
    )
    with Session(engine, autoflush=False) as session:
        repository = MarketDataRepository(session)
        cases = [gate_case(repository, bundle_id) for bundle_id in bundle_ids]
    keys = {(case["as_of_date"], case["market"], case["symbol"]) for case in cases}
    if len(keys) != len(cases):
        raise ValueError("Select a single frozen revision per date, market and symbol")
    if len({case["as_of_date"] for case in cases}) != 20:
        raise ValueError("Select bundles covering exactly 20 dates")
    fixture = {"schema_version": "1", "bundles": cases}
    write_fixture(output, gzip.compress(canonical_json(fixture).encode(), mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("bundle_ids", nargs="+")
    args = parser.parse_args()
    export_gate(args.backup, args.bundle_ids, args.output)


if __name__ == "__main__":
    main()
