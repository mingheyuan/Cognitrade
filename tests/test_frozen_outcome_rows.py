from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import update

from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.models import MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.strategies.backtesting.frozen_market_series import (
    read_frozen_market_rows,
)
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from tests.market_data.pit_fixtures import (
    AS_OF,
    build_query_proof,
    make_snapshot_input,
    make_snapshot_payload,
)


@pytest.fixture
def database() -> Iterator[StrategyDatabase]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        yield db
    finally:
        db.engine.dispose()


def seed(database: StrategyDatabase, case: str) -> str:
    payload = make_snapshot_payload("2_kline")
    actions = [{"date": AS_OF.isoformat(), "type": "split"}] if case == "split" else []
    factors = [
        {"date": (AS_OF - timedelta(days=1)).isoformat(), "factor": 1.0},
        {"date": AS_OF.isoformat(), "factor": 1.1 if case == "factor" else 1.0},
    ]
    payload.update(corporate_actions=actions, adjustment_factors=factors)
    fields = {
        key: dict(build_query_proof(key, len(rows)), query_scope="field", field=key)
        for key, rows in (
            ("corporate_actions", actions),
            ("adjustment_factors", factors),
        )
    }
    query: dict[str, object] = {
        "coverage": {"ohlcv_adjustment": "qfq" if case == "adjusted" else "unadjusted"}
    }
    if case != "unproven":
        query["field_queries"] = fields
    incoming = make_snapshot_input("2_kline", payload=payload, query_manifest=query)
    incoming.validation["adapter"] = "cognitrade_uzi_native_gate_fixture"
    with database.session() as session:
        snapshot = SnapshotIngestionService(MarketDataRepository(session)).ingest(
            incoming
        )
        if case == "corrupt":
            session.execute(
                update(MarketDataSnapshot)
                .where(MarketDataSnapshot.id == snapshot.id)
                .values(payload_json={**payload, "ohlcv": []})
            )
        return snapshot.id


def outcome(
    database: StrategyDatabase,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    return read_frozen_market_rows(
        database,
        InstrumentResolver.resolve_stock("600519"),
        start_date=AS_OF - timedelta(days=1),
        end_date=AS_OF,
        as_of_date=AS_OF,
    )


def test_older_candidate_used_only_after_rejecting_unadjusted_price_claim(
    database: StrategyDatabase,
) -> None:
    original = seed(database, "valid")
    seed(database, "adjusted")
    rows, source = outcome(database)
    assert source["snapshot_id"] == original
    assert source["adjustment"] == "raw"
    assert [row["date"] for row in rows] == ["2026-08-19", "2026-08-20"]


def test_rejections_preserve_candidate_and_field_order(
    database: StrategyDatabase,
) -> None:
    unproven = seed(database, "unproven")
    adjusted = seed(database, "adjusted")
    with pytest.raises(StrategyDomainError) as err:
        outcome(database)
    assert err.value.code == "market_history_missing_in_data_center"
    rejected = err.value.details["rejected_snapshots"]
    assert [(row["snapshot_id"], row["reason"]) for row in rejected] == [
        (adjusted, "price_adjustment_unverified"),
        (unproven, "corporate_action_coverage_unverified"),
    ]
    assert rejected[1]["errors"][0].startswith("corporate_actions:")
    assert rejected[1]["errors"][-1].startswith("adjustment_factors:")


@pytest.mark.parametrize(
    ("case", "kind"), [("split", "split"), ("factor", "adjustment_factor_changed")]
)
def test_corporate_actions_stop_selection_even_with_an_older_valid_series(
    database: StrategyDatabase, case: str, kind: str
) -> None:
    seed(database, "valid")
    current = seed(database, case)
    with pytest.raises(StrategyDomainError) as err:
        outcome(database)
    assert err.value.code == "report_replay_corporate_actions_unsupported"
    assert err.value.details["snapshot_id"] == current
    assert err.value.details["corporate_actions"][0]["type"] == kind


def test_corruption_is_not_treated_as_missing_dates(database: StrategyDatabase) -> None:
    current = seed(database, "corrupt")
    with pytest.raises(StrategyDomainError) as err:
        outcome(database)
    assert err.value.code == "market_snapshot_hash_mismatch"
    assert err.value.details == {"snapshot_id": current}
