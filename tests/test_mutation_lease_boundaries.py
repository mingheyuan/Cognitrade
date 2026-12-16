from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.idempotency import (
    ApiMutationIdempotencyService,
    MutationReplay,
    MutationReservation,
)
from research_system.strategies.models import ApiMutationRecord
from research_system.strategies.service import OwnerScope

OWNER = OwnerScope("tenant", "user", "actor")
START = datetime(2026, 6, 10, 1, 2, 3, tzinfo=UTC)


@pytest.fixture
def service() -> Iterator[ApiMutationIdempotencyService]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        yield ApiMutationIdempotencyService(db, lease_seconds=1)
    finally:
        db.close()


def _reserve(
    service: ApiMutationIdempotencyService, key: str
) -> MutationReplay | MutationReservation:
    return service.reserve(
        OWNER,
        idempotency_key=key,
        method="POST",
        request_target="/synthetic",
        request_hash="a" * 64,
    )


@pytest.mark.parametrize("key", ["    ", "!" * 129, "part one", "x\x7f", "中文"])
def test_reject_invalid_keys_before_reserving(
    service: ApiMutationIdempotencyService, key: str
) -> None:
    with pytest.raises(StrategyDomainError) as error:
        _reserve(service, key)
    assert (error.value.code, error.value.status_code) == (
        "invalid_idempotency_key",
        400,
    )


def test_trimmed_maximum_key_replays_list_payload_and_independent_headers(
    service: ApiMutationIdempotencyService,
) -> None:
    key = "~" * 128
    reserved = _reserve(service, "  " + key + "  ")
    assert isinstance(reserved, MutationReservation)
    headers = {"ETag": "one"}
    service.complete(OWNER, reserved, status_code=201, payload=["ok"], headers=headers)
    headers["ETag"] = "later"
    first = _reserve(service, key)
    assert isinstance(first, MutationReplay)
    first.headers.clear()
    assert _reserve(service, key) == MutationReplay(201, ["ok"], {"ETag": "one"})


def test_lease_can_be_reclaimed_at_equality_but_not_one_microsecond_earlier(
    service: ApiMutationIdempotencyService,
) -> None:
    with patch("research_system.strategies.idempotency.datetime") as clock:
        clock.now.return_value = START
        first = _reserve(service, "lease")
        assert isinstance(first, MutationReservation)
        clock.now.return_value = START + timedelta(seconds=30, microseconds=-1)
        with pytest.raises(StrategyConflict) as error:
            _reserve(service, "lease")
        assert error.value.code == "idempotency_request_in_progress"
        clock.now.return_value = START + timedelta(seconds=30)
        assert _reserve(service, "lease") == first
    with service.database.session() as session:
        row = session.get(ApiMutationRecord, first.record_id)
        assert row is not None
        assert row.lease_until == START.replace(tzinfo=None) + timedelta(seconds=60)
        assert row.status == "in_progress"
        assert row.response_json is None and row.response_status is None
        assert row.completed_at is None and row.response_headers_json == {}


def test_release_is_owner_scoped_and_a_released_reservation_cannot_complete(
    service: ApiMutationIdempotencyService,
) -> None:
    reservation = _reserve(service, "owner")
    assert isinstance(reservation, MutationReservation)
    service.release(OwnerScope("another", "user", "actor"), reservation)
    with pytest.raises(StrategyConflict) as error:
        _reserve(service, "owner")
    assert error.value.code == "idempotency_request_in_progress"
    service.release(OWNER, reservation)
    with pytest.raises(StrategyConflict) as error:
        service.complete(OWNER, reservation, status_code=200, payload=None)
    assert error.value.code == "idempotency_reservation_lost"
