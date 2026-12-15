import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from research_system.adapters.publication_dates import parse_publication_proof
from research_system.adapters.storage.resource_lease import FileResourceLeaseStore
from research_system.common.failures import record_runtime_failure


def test_independent_store_instances_respect_the_same_lease(tmp_path: Path) -> None:
    first = FileResourceLeaseStore(tmp_path)
    second = FileResourceLeaseStore(tmp_path)
    lease = first.acquire(resource_key="offline", metadata={}, lease_seconds=60)
    assert lease is not None
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", lease.lease_id)
    assert second.acquire(resource_key="offline", metadata={}, lease_seconds=60) is None
    assert first.release(lease)
    replacement = second.acquire(resource_key="offline", metadata={}, lease_seconds=60)
    assert replacement is not None
    assert replacement.lease_id != lease.lease_id
    assert not first.release(lease)
    assert second.release(replacement)


def test_malformed_metadata_uses_the_common_counter(
    caplog: pytest.LogCaptureFixture,
) -> None:
    record_runtime_failure("macro.publication_jsonld", ValueError("private"))
    parse_publication_proof(
        b'<meta name="date" content="2026-11-11"><script type="application/ld+json">private</script>',
        lower=datetime(2026, 11, 10, tzinfo=UTC),
        cutoff=datetime(2026, 11, 12, tzinfo=UTC),
    )
    counts = [
        int(n)
        for n in re.findall(
            r"macro.publication_jsonld failed type=\w+ count=(\d+)", caplog.text
        )
    ]
    assert len(counts) == 2
    assert counts[1] == counts[0] + 1
    assert "private" not in caplog.text
