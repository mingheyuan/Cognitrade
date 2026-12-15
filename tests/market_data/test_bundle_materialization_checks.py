"""Read the same frozen bundle through live links and pinned evidence."""

from collections.abc import Iterator
from datetime import timedelta

import pytest

from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundleMaterializer,
    BundlePublisher,
)
from research_system.market_data.evidence_bindings import freeze_evidence_bindings
from research_system.market_data.models import MarketDataBundle
from research_system.market_data.repository import MarketDataRepository
from research_system.strategies.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW, ingest_complete_set


@pytest.fixture
def published() -> Iterator[tuple[MarketDataRepository, MarketDataBundle]]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        with db.session() as session:
            repo, _ = ingest_complete_set(session)
            bundle = BundlePublisher(repo).publish(
                symbol="600519.SH",
                market="CN_EQUITY",
                as_of_date=AS_OF,
                now=NOW,
            )
            with session.no_autoflush:
                yield repo, bundle
            session.rollback()
    finally:
        db.close()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("symbol", "600000.SH", "another symbol"),
        ("market", "US_EQUITY", "another market"),
        ("as_of_date", AS_OF - timedelta(days=1), "another as-of date"),
        ("exchange_timezone", "UTC", "another exchange timezone"),
        ("dimension", "2_kline", "another dimension"),
        ("contract_version", "unrelated", "different contract version"),
        ("content_hash", "a" * 64, "snapshot hash drift"),
        ("payload_json", {"price": 1}, "payload hash verification failed"),
        ("revoked_at", NOW, "was revoked"),
    ],
)
def test_slot_errors_take_precedence_over_manifest_drift(
    published: tuple[MarketDataRepository, MarketDataBundle],
    field: str,
    value: object,
    message: str,
) -> None:
    repo, bundle = published
    first = repo.list_bundle_items(bundle.id)[0]
    snapshot = repo.require_snapshot(first.snapshot_id)
    setattr(snapshot, field, value)
    bundle.manifest_hash = "b" * 64
    with pytest.raises(BundleIntegrityError, match=message):
        BundleMaterializer(repo).materialize(bundle.id)


def test_reject_manifest_drift_with_intact_slots(
    published: tuple[MarketDataRepository, MarketDataBundle],
) -> None:
    repo, bundle = published
    bundle.manifest_hash = "c" * 64
    with pytest.raises(
        BundleIntegrityError, match="bundle manifest hash verification failed"
    ):
        BundleMaterializer(repo).materialize(bundle.id)


def test_frozen_evidence_proof_wins_over_current_links(
    published: tuple[MarketDataRepository, MarketDataBundle],
) -> None:
    repo, bundle = published
    bindings = freeze_evidence_bindings(
        repo, [i.snapshot_id for i in repo.list_bundle_items(bundle.id)]
    )
    reader = BundleMaterializer(repo)
    pinned = reader.materialize(bundle.id, evidence_bindings=bindings)
    assert pinned == reader.materialize(bundle.id)
    bindings[0]["content_hash"] = "d" * 64
    with pytest.raises(BundleIntegrityError, match="frozen evidence binding changed"):
        reader.materialize(bundle.id, evidence_bindings=bindings)
    assert pinned == reader.materialize(bundle.id)
