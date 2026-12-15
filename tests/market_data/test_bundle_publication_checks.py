"""Exercise the transaction boundary between proposal and confirmation."""

from collections.abc import Iterable, Iterator
from datetime import timedelta
from unittest.mock import patch

import pytest

from research_system.market_data.bundles import BundleIntegrityError, BundlePublisher
from research_system.market_data.models import MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.strategies.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW, ingest_complete_set


@pytest.fixture
def candidates() -> Iterator[MarketDataRepository]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        with db.session() as session:
            repo, _ = ingest_complete_set(session)
            yield repo
            session.rollback()
    finally:
        db.close()


def test_proposal_and_confirmation_share_order_and_identity(
    candidates: MarketDataRepository,
) -> None:
    publisher = BundlePublisher(candidates)
    proposal = publisher.propose(
        symbol=" 600519.sh ", market=" cn_equity ", as_of_date=AS_OF, now=NOW
    )
    assert candidates.list_bundles() == []
    bundle = publisher.publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        now=NOW,
        published_by="first",
        expected_manifest_hash=proposal["manifest_hash"],
    )
    assert [row.snapshot_id for row in candidates.list_bundle_items(bundle.id)] == [
        r["snapshot_id"] for r in proposal["items"]
    ]
    repeat = publisher.publish(
        symbol=" 600519.sh ",
        market=" cn_equity ",
        as_of_date=AS_OF,
        now=NOW + timedelta(seconds=1),
        published_by="second",
    )
    assert (repeat.id, repeat.revision, repeat.published_by) == (bundle.id, 1, "first")
    candidates.invalidate_bundle(
        bundle.id, reason="source revision", invalidated_at=NOW
    )
    with pytest.raises(BundleIntegrityError, match="previously invalidated"):
        publisher.publish(
            symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("missing", "disappeared"),
        ("revoked", "was revoked"),
        ("hash", "changed before persistence"),
        ("none", "changed before confirmation"),
    ],
)
def test_locked_candidates_precede_expected_manifest_comparison(
    candidates: MarketDataRepository,
    change: str,
    message: str,
) -> None:
    lock = candidates.lock_snapshots_for_update

    def lock_during_revision(ids: Iterable[str]) -> list[MarketDataSnapshot]:
        selected = lock(ids)
        if change == "missing":
            return selected[1:]
        if change == "revoked":
            selected[0].revoked_at = NOW
        if change == "hash":
            selected[0].content_hash = "a" * 64
        return selected

    with (
        patch.object(
            candidates, "lock_snapshots_for_update", side_effect=lock_during_revision
        ),
        pytest.raises(BundleIntegrityError, match=message),
    ):
        BundlePublisher(candidates).publish(
            symbol="600519.SH",
            market="CN_EQUITY",
            as_of_date=AS_OF,
            now=NOW,
            expected_manifest_hash="b" * 64,
        )
    with candidates.session.no_autoflush:
        assert candidates.list_bundles(include_invalidated=True) == []
