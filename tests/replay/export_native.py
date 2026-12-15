"""Freeze native projection and scoring inputs from pinned SQLite references.

The database stores the evidence bindings. Document bodies used by the
qualitative report live separately and are never opened by this extractor.
"""

from __future__ import annotations

import argparse
import json
import lzma
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_methodology import build_features
from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash
from research_system.market_data.bundles import native_transport_facts
from research_system.market_data.dimension_contracts import (
    registry_for_contract_version,
)
from research_system.market_data.evidence_bindings import load_bound_evidence
from research_system.market_data.native_projection import (
    native_quality,
    project_native_result,
)
from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    slots_for_manifest,
)
from research_system.market_data.repository import MarketDataRepository
from tests.replay.export_gate import snapshot_input, summarize_snapshot
from tests.replay.frozen import market_repository, write_fixture


@dataclass(frozen=True)
class ReferenceDatabase:
    backup: Path

    @contextmanager
    def session(self) -> Iterator[Session]:
        with market_repository(self.backup) as repository:
            yield repository.session


def read_reference(backup: Path, manifest_id: str) -> dict[str, Any]:
    with market_repository(backup) as repository:
        manifest = repository.get_report_manifest(manifest_id)
        if manifest is None:
            raise ValueError(f"No manifest {manifest_id}")
        gateway = DatabaseReportInputGateway(ReferenceDatabase(backup))
        reference = gateway.validate_frozen_report_manifest_reference(
            manifest_id=manifest.id,
            manifest_hash=manifest.manifest_hash,
            tenant_id=manifest.tenant_id,
            user_id=manifest.user_id,
        )
        for item in reference["items"]:
            bundle = repository.require_bundle(item["bundle_id"])
            item["bundle"] = {
                "bundle_id": bundle.id,
                "symbol": bundle.symbol,
                "market": bundle.market,
                "manifest_hash": bundle.manifest_hash,
                "contract_version": bundle.contract_version,
                "as_of_date": bundle.as_of_date.isoformat(),
                "expected_dimension_count": bundle.expected_dimension_count,
                "ready_dimension_count": bundle.ready_dimension_count,
                "revision": bundle.revision,
            }
        return {
            **reference,
            "evaluation_at": manifest.evaluation_at.replace(tzinfo=UTC).isoformat(),
            "workflow_pins": manifest.workflow_pins_json,
        }


def read_sources(
    repository: MarketDataRepository, item: dict[str, Any], version: str
) -> list[dict[str, Any]]:
    bundle = repository.require_bundle(item["bundle_id"])
    registry = registry_for_contract_version(bundle.contract_version)
    sources = []
    for slot in repository.list_bundle_items(bundle.id):
        snapshot = repository.require_snapshot(slot.snapshot_id)
        source = snapshot_input(repository, snapshot)
        evidence = load_bound_evidence(
            repository, snapshot.id, item["context"]["evidence_bindings"]
        )
        transport = native_transport_facts(
            snapshot,
            evidence=evidence,
            cutoff_at=bundle.cutoff_at.replace(tzinfo=UTC),
            projection_version=version,
        )
        # Keep the complete native payload. Only the query metadata is narrowed.
        source["query_manifest_json"] = summarize_snapshot(source)[
            "query_manifest_json"
        ]
        if content_hash(
            project_native_result(snapshot, version=version)
        ) != content_hash(
            project_native_result(SimpleNamespace(**source), version=version)
        ):
            raise ValueError(f"Projection changed when compacting {snapshot.id}")
        sources.append(
            {
                "snapshot": source,
                "snapshot_id": snapshot.id,
                "snapshot_type": registry.get(slot.dimension).snapshot_type,
                "content_hash": snapshot.content_hash,
                "evidence_grade": snapshot.evidence_grade,
                "provider": evidence[0].provider if evidence else None,
                "transport": transport,
            }
        )
    return sources


def project_stock(
    manifest: dict[str, Any], symbol: str, sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    version = manifest["workflow_pins"]["snapshot_projection_version"]
    rows = []
    for source in sources:
        snapshot = SimpleNamespace(**source["snapshot"])
        projected = project_native_result(snapshot, version=version)
        # Features include the full capital-flow and sentiment audit dictionaries.
        audit = {
            "evidence_grade": source["evidence_grade"],
            "validation": snapshot.validation_json,
            "normalized_payload_hash": source["content_hash"],
        }
        if snapshot.dimension == "0_basic":
            audit["normalized_payload"] = {
                key: value
                for key, value in snapshot.payload_json.items()
                if key not in {"_uzi_top_level_fields", "_uzi_raw_result"}
            }
        rows.append(
            {
                "snapshot_id": source["snapshot_id"],
                "snapshot_type": source["snapshot_type"],
                "snapshot_date": manifest["as_of_date"],
                "symbol": symbol,
                "query_manifest": snapshot.query_manifest_json,
                "source": {
                    "skill": "market_data_bundle",
                    "vendor": source["provider"]
                    if source["provider"] is not None
                    else "database",
                    "source_id": source["snapshot_id"],
                    "dim": snapshot.dimension,
                    "from_cache": False,
                },
                "facts": {
                    **projected["data"],
                    "availability": native_quality(snapshot),
                    "_uzi_raw_result": projected,
                    "_market_data_audit": audit,
                    **source["transport"],
                },
            }
        )
    return rows


def project_reference(
    manifest: dict[str, Any], symbol: str, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    items = [
        {**item, "snapshots": rows} if item["symbol"] == symbol else item
        for item in manifest["items"]
    ]
    return slots_for_manifest({**manifest, "items": items}, symbols=[symbol])


def native_case(
    repository: MarketDataRepository, manifest: dict[str, Any], item: dict[str, Any]
) -> dict[str, Any]:
    symbol = item["symbol"]
    version = manifest["workflow_pins"]["snapshot_projection_version"]
    sources = read_sources(repository, item, version)
    rows = project_stock(manifest, symbol, sources)
    slots = project_reference(manifest, symbol, rows)
    raw = build_uzi_raw(slots["snapshots"], symbol)
    return {
        "symbol": symbol,
        "sources": sources,
        "expected": {
            "projection_hash": content_hash(slots),
            "raw_hash": content_hash(raw),
            "features_hash": content_hash(build_features(rows, symbol)),
            "scores": import_module("lib.pipeline.score_fns").score_dimensions(raw),
        },
    }


def export_native(
    backup: Path,
    manifest_ids: list[str],
    portfolio_dates: set[str],
    symbol: str,
    output: Path,
) -> None:
    manifests = [read_reference(backup, key) for key in manifest_ids]
    days = {reference["as_of_date"] for reference in manifests}
    if len(days) != 20 or len(manifests) != 20:
        raise ValueError("Expected one frozen manifest per day for 20 days")
    if len(portfolio_dates) != 3 or not portfolio_dates <= days:
        raise ValueError("Select three portfolio dates from the frozen period")
    compressor = lzma.LZMACompressor(preset=4)
    blocks = []
    for manifest in manifests:
        day = manifest["as_of_date"]
        items = manifest["items"]
        if len(items) != 10 or symbol not in {item["symbol"] for item in items}:
            raise ValueError(f"Expected ten holdings including {symbol} on {day}")
        for item in items:
            if day in portfolio_dates or item["symbol"] == symbol:
                with market_repository(backup) as repository:
                    case = native_case(repository, manifest, item)
                # Stream a single stock at a time, retaining source field order.
                record = {"schema_version": "1", "manifest": manifest, **case}
                line = json.dumps(
                    record, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                )
                blocks.append(compressor.compress(line.encode() + b"\n"))
    blocks.append(compressor.flush())
    write_fixture(output, b"".join(blocks))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("symbol")
    parser.add_argument("--portfolio-dates", nargs=3, required=True)
    parser.add_argument("manifest_ids", nargs=20)
    args = parser.parse_args()
    export_native(
        args.backup,
        args.manifest_ids,
        set(args.portfolio_dates),
        args.symbol,
        args.output,
    )


if __name__ == "__main__":
    main()
