from __future__ import annotations

from pathlib import Path

from domain_packs.finance_ashare.tools.snapshot_collector import (
    collect_snapshot_bundle,
    collect_snapshots,
)
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.runtime.platform.settings import Settings


def test_absent_sector_returns_one_gap_without_provider_tasks(tmp_path: Path) -> None:
    updates: list[dict[str, object]] = []
    rows = collect_snapshots(
        query="industry",
        symbols=[],
        snapshot_types=["sector", "sector"],
        provider_registry=VendorProviderRegistry(Settings.from_env(tmp_path)),
        progress_callback=updates.append,
    )
    assert len(rows) == 1
    assert rows[0]["snapshot_type"] == "sector"
    assert rows[0]["facts"]["data_gap"] == ["sector_scope_missing"]
    assert rows[0]["degraded"] is True
    assert updates == []


def test_quick_scan_with_no_stocks_is_an_empty_collection(tmp_path: Path) -> None:
    bundle = collect_snapshot_bundle(
        query="scan",
        symbols=[],
        snapshot_types=[],
        intent="quick_scan",
        provider_registry=VendorProviderRegistry(Settings.from_env(tmp_path)),
    )
    assert bundle["snapshots"] == []
    assert bundle["symbols"] == []
    assert bundle["candidate_universe"] == []
    assert bundle["collection"]["candidate_count"] == 0
    assert bundle["collection"]["requested_snapshot_types"] == []
    assert (
        bundle["collection"]["uzi_recovery"]["strict_stage"]["disabled_reason"]
        == "standalone_uzi_command"
    )
