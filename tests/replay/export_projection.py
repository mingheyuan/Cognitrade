"""Extract three ten-stock archived manifests and their pre-projection inputs."""

from __future__ import annotations

import argparse
import gzip
import json
from datetime import date
from pathlib import Path
from typing import Any

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash
from research_system.market_data.contracts import canonical_json
from research_system.market_data.report_inputs import (
    slots_for_manifest,
    validate_bundle_only_input,
)
from research_system.market_data.repository import MarketDataRepository
from tests.replay.export_gate import snapshot_input
from tests.replay.frozen import market_repository, offline_path, write_fixture


def read_manifest(repository: MarketDataRepository, path: Path) -> dict[str, Any]:
    archive = offline_path(path)
    manifest = json.loads(archive.read_bytes())
    if archive.name != f"report-data-manifest-{content_hash(manifest)}.json":
        raise ValueError(f"Archive content hash mismatch: {path.name}")
    key = manifest["manifest_id"]
    stored = repository.get_report_manifest(key)
    if stored is None or stored.status != "frozen" or stored.invalidated_at is not None:
        raise ValueError(f"Missing or invalidated manifest {key}")
    if stored.manifest_hash != manifest[
        "manifest_hash"
    ] or stored.as_of_date != date.fromisoformat(manifest["as_of_date"]):
        raise ValueError(f"Frozen manifest identity mismatch: {key}")
    items = repository.list_report_manifest_items(key)
    for item, row in zip(items, manifest["items"], strict=True):
        if (
            item.ordinal,
            item.symbol,
            item.market,
            item.bundle_id,
            item.bundle_manifest_hash,
        ) != (
            row["ordinal"],
            row["symbol"],
            row["market"],
            row["bundle_id"],
            row["bundle_manifest_hash"],
        ):
            raise ValueError(f"Manifest item mismatch: {key} {item.symbol}")
        bundle = repository.require_bundle(item.bundle_id)
        if (
            bundle.status != "published"
            or bundle.invalidated_at is not None
            or bundle.manifest_hash != item.bundle_manifest_hash
        ):
            raise ValueError(f"Invalidated or changed bundle {bundle.id}")
    return manifest


def stock_rows(manifest: dict[str, Any], symbol: str) -> list[dict[str, Any]]:
    slots = slots_for_manifest(manifest, symbols=[symbol])
    validate_bundle_only_input(
        snapshots=slots["snapshots"],
        manifest=slots["report_data_manifest"],
        bundle=slots["market_data_bundle"],
        symbols=[symbol],
    )
    return slots["snapshots"]


def projection_case(repository: MarketDataRepository, path: Path) -> dict[str, Any]:
    manifest = read_manifest(repository, path)
    if len(manifest["items"]) != 10:
        raise ValueError(f"Expected ten holdings in {manifest['manifest_id']}")
    inputs = {}
    expected = {}
    for item in manifest["items"]:
        symbol = item["symbol"]
        rows = stock_rows(manifest, symbol)
        for row in rows:
            snapshot = repository.require_snapshot(row["snapshot_id"])
            if (
                snapshot.revoked_at is not None
                or snapshot.content_hash != row["content_hash"]
            ):
                raise ValueError(f"Invalidated or changed snapshot {snapshot.id}")
            inputs[snapshot.id] = snapshot_input(repository, snapshot)
        expected[symbol] = {
            "snapshots_hash": content_hash(rows),
            "native_input_hash": content_hash(build_uzi_raw(rows, symbol)),
        }
    return {"manifest": manifest, "source_snapshots": inputs, "expected": expected}


def export_projection(backup: Path, archives: list[Path], output: Path) -> None:
    with market_repository(backup) as repository:
        cases = [projection_case(repository, path) for path in archives]
    if len(cases) != 3 or len({case["manifest"]["as_of_date"] for case in cases}) != 3:
        raise ValueError(
            "Select one ten-stock manifest for each of three distinct dates"
        )
    fixture = {"schema_version": "1", "cases": cases}
    write_fixture(output, gzip.compress(canonical_json(fixture).encode(), mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("archives", type=Path, nargs="+")
    args = parser.parse_args()
    export_projection(args.backup, args.archives, args.output)


if __name__ == "__main__":
    main()
