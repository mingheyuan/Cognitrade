"""Lease expiry uses the same instant for SQLite timestamps and Agent checkpoint text."""

from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import Mock, patch

import pytest

from research_system.market_data.collection_leases import (
    CollectionLeases,
    LeaseSignals,
    lease_expired,
)


@pytest.mark.parametrize("stamp", [
    "2025-05-15T09:00:00Z",
    "2025-05-15T17:00:00+08:00",
    datetime(2025, 5, 15, 9),
    datetime(2025, 5, 15, 9, tzinfo=UTC),
])
def test_lease_stops_at_deadline(stamp: str | datetime) -> None:
    deadline = datetime(2025, 5, 15, 9, tzinfo=UTC)
    assert not lease_expired(stamp, now=deadline - timedelta(microseconds=1))
    assert lease_expired(stamp, now=deadline)


def test_malformed_checkpoint_does_not_restore_lease_or_expose_contents(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2025, 5, 15, 9, tzinfo=UTC)
    assert lease_expired(None, now=now)
    assert lease_expired("2025-05-15Z15:00:00", now=now)
    assert lease_expired("invalid private text", now=now)
    assert "market.lease_expiry failed type=ValueError count=" in caplog.text
    assert "private text" not in caplog.text


@pytest.mark.parametrize("requested", [False, True])
def test_renewal_failure_distinguishes_cancellation_from_loss(requested: bool) -> None:
    leases = CollectionLeases(Mock())
    signals = LeaseSignals()
    stop = Mock(spec=Event)
    stop.wait.return_value = False
    with (
        patch.object(leases, "renew_collection_lease", side_effect=[OSError("busy"), False]) as renew,
        patch.object(leases, "_durable_worker_cancel_requested", return_value=requested) as cancelled,
    ):
        leases.heartbeat_lease(
            "job", "worker", stop, signals, recovery=False, lease_deadline=datetime.now(UTC) + timedelta(minutes=1),
        )
    assert renew.call_count == 2
    cancelled.assert_called_once_with("job", "worker", recovery=False)
    assert signals.cancel_requested.is_set() is requested
    assert signals.lost.is_set() is not requested
