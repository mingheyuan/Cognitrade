"""Proposal hashes bind complete manifests and reject conflicting confirmations."""

from datetime import UTC, datetime
from threading import RLock

import pytest
from sqlalchemy import select

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.collection_publication import (
    CollectionPublication,
    FreezeWindow,
)
from research_system.market_data.contracts import canonical_hash
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.models import MarketDataBundle, MarketDataCollectionJob
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW, ingest_complete_set


def test_legacy_cutoffs_use_the_original_instant_and_last_saved_value() -> None:
    first = {"symbol": "600519.SH", "as_of_date": AS_OF.isoformat(), "cutoff_at": NOW.isoformat()}
    later = {**first, "cutoff_at": "2026-08-20T03:02:00Z"}
    window = FreezeWindow.from_db(
        {"evaluated_at": "2026-08-20T11:00:00+08:00", "bundles": [first, later]}, None,
    )
    assert window.evaluated_at == NOW
    assert window.cutoffs == {("600519.SH", AS_OF.isoformat()): later["cutoff_at"]}
    assert FreezeWindow.from_db(None, datetime(2026, 8, 20, 3)).evaluated_at == NOW.astimezone(UTC)


def test_proposal_hash_binds_full_manifest_and_confirmation_is_idempotent() -> None:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    publication = CollectionPublication(db, DEFAULT_DIMENSION_REGISTRY, RLock())
    try:
        with db.session() as session:
            ingest_complete_set(session)
            job = MarketDataCollectionJob(
                tenant_id="t", user_id="u", requested_by="u", idempotency_key="freeze",
                status="succeeded", symbols_json=["600519.SH"],
                dimensions_json=list(DEFAULT_DIMENSION_REGISTRY.dimension_ids),
                start_date=AS_OF, end_date=AS_OF, completed_at=NOW,
            )
            session.add(job)
            session.flush()
            key = job.id
        reference = publication.refresh_candidate(key)
        assert reference is not None
        with db.session() as session:
            candidate = session.get_one(MarketDataCollectionJob, key).checkpoint_json["publication_candidate"]
            manifest = candidate["bundles"][0]
            assert len(manifest["items"]) == 22
            assert reference["proposal_hash"] == canonical_hash({
                "version": "market-data-freeze-proposal-v1", "job_id": key,
                "evaluated_at": NOW.isoformat(), "bundles": [manifest],
            })
        first = publication.confirm_freeze(
            key, proposal_hash=reference["proposal_hash"], acknowledge_degraded=False, published_by="one",
        )
        second = publication.confirm_freeze(
            key, proposal_hash=reference["proposal_hash"], acknowledge_degraded=False, published_by="two",
        )
        assert first == second
        assert second["confirmed_by"] == "one"
        with pytest.raises(CollectionJobError) as changed:
            publication.confirm_freeze(
                key, proposal_hash="stale", acknowledge_degraded=True, published_by="three",
            )
        assert changed.value.code == "collection_freeze_proposal_changed"
        with db.session() as session:
            bundle = session.scalars(select(MarketDataBundle)).one()
            assert bundle.manifest_hash == manifest["manifest_hash"]
    finally:
        db.close()
