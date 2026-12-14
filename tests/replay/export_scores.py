"""Capture baseline features and native dimension scores on 20 days of frozen inputs."""

from __future__ import annotations

import argparse
import gzip
from importlib import import_module
from pathlib import Path
from typing import Any

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_methodology import build_features
from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash
from research_system.market_data.contracts import canonical_json
from research_system.market_data.repository import MarketDataRepository
from tests.replay.export_projection import read_manifest, stock_rows
from tests.replay.frozen import market_repository, write_fixture


def score_case(
    repository: MarketDataRepository, path: Path, symbol: str
) -> dict[str, Any]:
    manifest = read_manifest(repository, path)
    rows = stock_rows(manifest, symbol)
    raw = build_uzi_raw(rows, symbol)
    raw_hash = content_hash(raw)
    features = build_features(rows, symbol)
    # Only the pure scoring entry is needed. Synthesis can request additional inputs.
    dimensions = import_module("lib.pipeline.score_fns").score_dimensions(raw)
    return {
        "manifest_id": manifest["manifest_id"],
        "manifest_hash": manifest["manifest_hash"],
        "as_of_date": manifest["as_of_date"],
        "symbol": symbol,
        "snapshots": rows,
        "expected": {
            "raw_hash": raw_hash,
            "features_hash": content_hash(features),
            "scores": dimensions,
        },
    }


def export_scores(
    backup: Path, archives: list[Path], symbol: str, output: Path
) -> None:
    with market_repository(backup) as repository:
        cases = [score_case(repository, path, symbol) for path in archives]
    if len(cases) != 20 or len({case["as_of_date"] for case in cases}) != 20:
        raise ValueError("Select one input per day for 20 distinct dates")
    fixture = {"schema_version": "1", "cases": cases}
    write_fixture(output, gzip.compress(canonical_json(fixture).encode(), mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("symbol")
    parser.add_argument("archives", type=Path, nargs="+")
    args = parser.parse_args()
    export_scores(args.backup, args.archives, args.symbol, args.output)


if __name__ == "__main__":
    main()
