"""Whole-snapshot decisions must be atomic across all conflicting fields."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from research_system.configuration import Settings
from research_system.market_data.instruments import SecurityIdentityResolver
from research_system.market_data.models import MarketDataConflict, MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.service import (
    MarketDataCenterService,
    MarketDataServiceError,
)
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW


@pytest.fixture
def conflicts(tmp_path: Path) -> Iterator[MarketDataCenterService]:
    db = StrategyDatabase("sqlite://")
    db.create_schema()
    with db.session() as session:
        for key in ("a", "b", "c"):
            session.add(
                MarketDataSnapshot(
                    id=key,
                    symbol="600519.SH",
                    market="CN_EQUITY",
                    exchange_timezone="Asia/Shanghai",
                    dimension="0_basic",
                    contract_version="test",
                    as_of_date=AS_OF,
                    status="available",
                    evidence_grade="A",
                    effective_at=NOW,
                    published_at=NOW,
                    observed_at=NOW,
                    ingested_at=NOW,
                    content_hash=key * 64,
                )
            )
        session.flush()
        for key, ids in (("price", "ab"), ("name", "ba"), ("volume", "ac")):
            session.add(
                MarketDataConflict(
                    id=key,
                    field_path=key,
                    symbol="600519.SH",
                    market="CN_EQUITY",
                    dimension="0_basic",
                    as_of_date=AS_OF,
                    cutoff_at=NOW,
                    snapshot_id="a",
                    candidate_values_json=[
                        {"candidate_id": candidate} for candidate in ids
                    ],
                )
            )
    service = MarketDataCenterService(
        db, Settings.from_env(tmp_path), identity_resolver=SecurityIdentityResolver()
    )
    try:
        yield service
    finally:
        service.close()
        db.close()


@pytest.mark.parametrize("action", ["select_candidate", "mark_invalid"])
def test_same_set_resolved_once_and_other_set_stays_open(
    conflicts: MarketDataCenterService,
    action: str,
) -> None:
    decision = {"resolution": action, "reason": "verified"}
    if action == "select_candidate":
        decision["selected_snapshot_id"] = "b"
    response = conflicts.resolve_conflict("price", actor_id="actor", request=decision)
    assert response["resolved_candidate_id"] == "b"
    assert response["resolution"]["resolved_conflict_ids"] == ["name", "price"]
    replay = conflicts.resolve_conflict("name", actor_id="second", request=decision)
    assert replay["resolved_by"] == "actor"
    assert replay["resolution"] == response["resolution"]
    with conflicts.database.session() as session:
        assert session.scalars(
            select(MarketDataConflict.id).where(MarketDataConflict.status == "open")
        ).all() == ["volume"]
        repo = MarketDataRepository(session)
        assert repo.require_snapshot("a").superseded_by_id == "b"
        assert repo.require_snapshot("b").revoked_at is None
        assert repo.require_snapshot("c").revoked_at is None
    with pytest.raises(MarketDataServiceError) as changed:
        conflicts.resolve_conflict(
            "name",
            actor_id="second",
            request={"resolution": "select_candidate", "selected_snapshot_id": "a"},
        )
    assert (changed.value.code, changed.value.status_code) == (
        "conflict_winner_immutable",
        409,
    )


def test_failed_revocation_rolls_back_every_field(
    conflicts: MarketDataCenterService,
) -> None:
    with (
        patch.object(
            MarketDataRepository,
            "revoke_snapshot",
            side_effect=ValueError("scope changed"),
        ),
        pytest.raises(MarketDataServiceError) as error,
    ):
        conflicts.resolve_conflict(
            "price", actor_id="actor", request={"resolution": "mark_invalid"}
        )
    assert error.value.code == "conflict_resolution_invalid"
    with conflicts.database.session() as session:
        assert all(
            row.status == "open" and row.resolved_by is None
            for row in session.scalars(select(MarketDataConflict))
        )
        assert all(
            row.revoked_at is None
            for row in session.scalars(select(MarketDataSnapshot))
        )
