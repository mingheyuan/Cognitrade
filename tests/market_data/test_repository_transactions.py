"""Check the repository's transaction across snapshots, bundles and frozen reports."""

import pytest

from research_system.market_data.models import (
    ReportDataManifest,
    ReportDataManifestItem,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW, seed_strict_bundle


def freeze_input(database: StrategyDatabase) -> tuple[str, str, str]:
    seed_strict_bundle(database)
    with database.session() as session:
        repo = MarketDataRepository(session)
        [bundle] = repo.list_bundles(as_of_date=AS_OF)
        snapshot_id = repo.list_bundle_items(bundle.id)[0].snapshot_id
        manifest = repo.add_report_manifest(
            ReportDataManifest(
                tenant_id="tenant",
                user_id="user",
                report_kind="single_stock",
                contract_version=bundle.contract_version,
                evaluation_at=NOW,
                as_of_date=AS_OF,
                manifest_hash="a" * 64,
                frozen_by="user",
                frozen_at=NOW,
            )
        )
        repo.add_report_manifest_item(
            ReportDataManifestItem(
                manifest_id=manifest.id,
                ordinal=0,
                symbol=bundle.symbol,
                market=bundle.market,
                bundle_id=bundle.id,
                bundle_manifest_hash=bundle.manifest_hash,
            )
        )
        return snapshot_id, bundle.id, manifest.id


def test_rollback_restores_snapshot_bundle_and_report() -> None:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    snapshot_id, bundle_id, manifest_id = freeze_input(database)

    def revoke_then_read_missing_snapshot() -> None:
        with database.session() as session:
            repo = MarketDataRepository(session)
            repo.revoke_snapshot(
                snapshot_id, reason="correction", revoked_by="owner", revoked_at=NOW
            )
            assert repo.require_bundle(bundle_id).status == "invalidated"
            manifest = repo.get_report_manifest(manifest_id)
            assert manifest is not None and manifest.status == "invalidated"
            repo.require_snapshot("missing")

    with pytest.raises(KeyError, match="snapshot not found"):
        revoke_then_read_missing_snapshot()
    with database.session() as session:
        repo = MarketDataRepository(session)
        assert repo.require_snapshot(snapshot_id).revoked_at is None
        assert repo.require_bundle(bundle_id).status == "published"
        manifest = repo.get_report_manifest(manifest_id)
        assert manifest is not None and manifest.status == "frozen"
    database.close()


def test_repeated_revocation_keeps_the_first_reason() -> None:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    snapshot_id, bundle_id, manifest_id = freeze_input(database)
    for reason in ("corrected", "late"):
        with database.session() as session:
            repo = MarketDataRepository(session)
            repo.revoke_snapshot(
                snapshot_id, reason=reason, revoked_by="user", revoked_at=NOW
            )
    with database.session() as session:
        repo = MarketDataRepository(session)
        assert repo.require_snapshot(snapshot_id).revoke_reason == "corrected"
        assert repo.list_bundles(as_of_date=AS_OF) == []
        bundle = repo.require_bundle(bundle_id)
        manifest = repo.get_report_manifest(manifest_id)
        assert manifest is not None and manifest.status == "invalidated"
        assert manifest.invalidation_reason == bundle.invalidation_reason
        assert (
            manifest.invalidation_reason == f"snapshot {snapshot_id} revoked: corrected"
        )
    database.close()
