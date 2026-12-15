from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from research_system.strategies.database import StrategyDatabase
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import CanonicalUziAnalysis, OrchestrationJob
from research_system.strategies.reports.canonical import (
    CanonicalAnalysisStore,
    canonical_uzi_key,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope

AS_OF = date(2026, 8, 3)
SCOPE = OwnerScope("tenant", "user", "actor")
SYMBOL = "688012.SH"
PIN = "pin"
HASHES = {SYMBOL: "input-1"}


@pytest.fixture
def workers() -> Iterator[tuple[CanonicalAnalysisStore, CanonicalAnalysisStore]]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    repository = StrategyRepository()
    stores = []
    try:
        with database.session() as session:
            for name in ("first", "second"):
                session.add(OrchestrationJob(
                    id=name, tenant_id="tenant", user_id="user", job_type="single_day",
                    idempotency_key=name, status="running", request_json={}, progress_json={},
                ))
                read = Mock(return_value=(
                    {"uzi_overall_score": 78.0, "report_allowed": True, "critical_count": 0},
                    f"artifact-{name}", f"hash-{name}", 0.9, [],
                ))
                stores.append(CanonicalAnalysisStore(ReportJobStore(database, repository, name), read, Mock()))
        yield stores[0], stores[1]
    finally:
        database.close()


def publish_result(worker: CanonicalAnalysisStore, owned: dict[str, str]) -> None:
    job = worker.jobs.worker_id
    worker.publish(
        SCOPE, job_id=job, owned=owned, as_of=AS_OF, pin_hash=PIN,
        batch={"holdings": [{
            "symbol": SYMBOL, "child_run_id": f"run-{job}", "report_available": True, "status": "completed",
        }]},
    )


def test_expired_owner_cannot_publish_after_takeover(
    workers: tuple[CanonicalAnalysisStore, CanonicalAnalysisStore],
) -> None:
    first, second = workers
    key = canonical_uzi_key(SYMBOL, AS_OF, PIN, HASHES[SYMBOL])
    initial = first.reserve_bulk(SCOPE, "first", AS_OF, PIN, HASHES, {SYMBOL}, {SYMBOL})
    assert initial.owned == {SYMBOL: key}
    waiting = second.reserve_bulk(SCOPE, "second", AS_OF, PIN, HASHES, {SYMBOL}, {SYMBOL})
    assert waiting.pending == {key: SYMBOL} and not waiting.owned
    with first.jobs.database.session() as session:
        row = session.scalars(select(CanonicalUziAnalysis)).one()
        row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    acquired = second.reserve_bulk(SCOPE, "second", AS_OF, PIN, HASHES, {SYMBOL}, {SYMBOL})
    assert acquired.owned == initial.owned and not acquired.pending
    publish_result(first, initial.owned)
    with first.jobs.database.session() as session:
        row = session.scalars(select(CanonicalUziAnalysis)).one()
        assert row.producer_job_id == "second" and row.status == "reserved"
        assert row.run_id is None and row.lease_owner == "second"
    publish_result(second, acquired.owned)
    publish_result(first, initial.owned)
    reused = first.reserve_bulk(SCOPE, "first", AS_OF, PIN, HASHES, {SYMBOL}, set())
    assert reused.reuse[SYMBOL] == {
        "run_id": "run-second", "artifact_id": "artifact-second", "content_hash": "hash-second", "confidence": 0.9,
    }
    assert not reused.pending and not reused.owned


def test_reservations_distinguish_manifest_and_limit_to_requested_symbols(
    workers: tuple[CanonicalAnalysisStore, CanonicalAnalysisStore],
) -> None:
    first, second = workers
    initial = first.reserve_bulk(SCOPE, "first", AS_OF, PIN, HASHES, {SYMBOL, "other"}, {SYMBOL})
    assert set(initial.owned) == {SYMBOL}
    changed = second.reserve_bulk(SCOPE, "second", AS_OF, PIN, {SYMBOL: "input-2"}, {SYMBOL}, {SYMBOL})
    assert changed.owned[SYMBOL] != initial.owned[SYMBOL]
    assert not changed.pending and not changed.reuse
    with second.jobs.database.session() as session:
        assert set(session.scalars(select(CanonicalUziAnalysis.canonical_key))) == {
            initial.owned[SYMBOL], changed.owned[SYMBOL],
        }


def test_storage_failure_preserves_original_retry_limit_and_error() -> None:
    jobs = Mock()
    jobs.database.is_sqlite = True
    failure = OperationalError("BEGIN", (), OSError("storage unavailable"))
    jobs.database.session.side_effect = failure
    clock = Mock()
    store = CanonicalAnalysisStore(jobs, Mock(), clock)
    with pytest.raises(OperationalError) as caught:
        store.reserve_bulk(SCOPE, "first", AS_OF, PIN, HASHES, {SYMBOL}, {SYMBOL})
    assert caught.value is failure
    assert jobs.database.session.call_count == 8
    assert [call.args[0] for call in clock.sleep.call_args_list] == [0.05 * i for i in range(1, 8)]
