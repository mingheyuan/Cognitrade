"""Validate extraction against the built-in, offline 22-slot market-data factory."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_methodology import build_features
from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash
from research_system.market_data.native_projection import project_native_result
from research_system.market_data.report_inputs import DatabaseReportInputGateway
from research_system.strategies.database import StrategyDatabase
from tests.market_data.test_pit_core import AS_OF, NOW, seed_strict_bundle
from tests.replay.export_native import native_case, read_reference
from tests.replay.export_projection import projection_case, read_manifest
from tests.replay.export_scores import score_case
from tests.replay.frozen import market_repository


def test_preserves_inputs_before_and_after_projection(tmp_path: Path) -> None:
    backup = tmp_path / "market.sqlite3"
    symbols = [f"600{num}.SH" for num in range(519, 529)]
    with closing(StrategyDatabase("sqlite:///:memory:")) as database:
        database.create_schema()
        for symbol in symbols:
            seed_strict_bundle(database, symbol)
        gateway = DatabaseReportInputGateway(
            database,
            clock=lambda: NOW,
            runtime_settings=SimpleNamespace(
                default_model="fixture", provider_name="fixture"
            ),
        )
        manifest = gateway.freeze_report_manifest(
            symbols=symbols,
            as_of_date=AS_OF,
            tenant_id="tenant",
            user_id="user",
            workflow_pins={"research_profile": "medium"},
            context={},
        )
        with (
            closing(database.engine.raw_connection()) as raw,
            closing(sqlite3.connect(backup)) as copy,
        ):
            raw.driver_connection.backup(copy)
    reference = read_reference(backup, manifest["manifest_id"])
    archive = tmp_path / f"report-data-manifest-{content_hash(manifest)}.json"
    archive.write_text(json.dumps(manifest, default=str), encoding="utf-8")
    with market_repository(backup) as repository:
        projection = projection_case(repository, archive)
        score = score_case(repository, archive, symbols[0])
        native = native_case(repository, reference, reference["items"][0])
        archive.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="Archive content hash mismatch"):
            read_manifest(repository, archive)
    version = manifest["workflow_pins"]["snapshot_projection_version"]
    for item in manifest["items"]:
        rows = item["snapshots"]
        expected = projection["expected"][item["symbol"]]
        assert content_hash(rows) == expected["snapshots_hash"]
        assert (
            content_hash(build_uzi_raw(rows, item["symbol"]))
            == expected["native_input_hash"]
        )
        for row in rows:
            source = SimpleNamespace(
                **projection["source_snapshots"][row["snapshot_id"]]
            )
            assert (
                project_native_result(source, version=version)
                == row["facts"]["_uzi_raw_result"]
            )
    first = manifest["items"][0]
    features = build_features(first["snapshots"], first["symbol"])
    raw_data = build_uzi_raw(first["snapshots"], first["symbol"])
    assert content_hash(raw_data) == score["expected"]["raw_hash"]
    assert content_hash(features) == score["expected"]["features_hash"]
    assert (
        import_module("lib.pipeline.score_fns").score_dimensions(raw_data)
        == score["expected"]["scores"]
    )
    assert native["symbol"] == score["symbol"]
    for key in ("raw_hash", "features_hash", "scores"):
        assert native["expected"][key] == score["expected"][key]
