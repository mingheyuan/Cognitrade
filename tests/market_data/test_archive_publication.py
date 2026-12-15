"""Publication timing follows the bound evidence."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from research_system.market_data.contracts import EvidenceGrade, EvidenceInput
from research_system.market_data.models import MarketDataEvidence
from research_system.market_data.research_archive import (
    ArchiveEvidenceError,
    archive_error_details,
    research_publication_projection,
)


@pytest.mark.parametrize("kind", ["research_document", "structured"])
@pytest.mark.parametrize("basis", ["observed_upper_bound", "publisher_published_at"])
def test_projection_matches_input_stored_and_external_evidence(
    kind: str, basis: str
) -> None:
    observed = datetime(2026, 11, 9, 18, tzinfo=timezone(timedelta(hours=8)))
    stored = observed.astimezone(UTC).replace(tzinfo=None)
    meta = {"publication_time_basis": basis}
    source = EvidenceInput(
        provider="archive",
        source_kind=kind,
        published_at=observed,
        observed_at=observed,
        metadata=meta,
        grade=EvidenceGrade.A,
        inline_content="Extracted text",
    )
    row = MarketDataEvidence(source_kind=kind, observed_at=stored, metadata_json=meta)
    projection = research_publication_projection(source)
    assert projection == research_publication_projection(row)
    assert projection == research_publication_projection(
        SimpleNamespace(source_kind=kind, observed_at=observed, metadata=meta)
    )
    assert projection == research_publication_projection(
        SimpleNamespace(source_kind=kind, observed_at=stored, metadata_json=meta)
    )
    if basis == "observed_upper_bound" and kind == "research_document":
        assert projection["published_at"] is None
        assert projection["publisher_published_at"] is None
        assert projection["visible_by"] == "2026-11-09T10:00:00+00:00"
    else:
        assert projection == {}


def test_archive_and_transport_errors_keep_their_respective_details() -> None:
    class TransportFailure(Exception):
        code = "limited"
        response = SimpleNamespace(status_code=429)

    assert archive_error_details(ArchiveEvidenceError("missing", "file missing")) == {
        "reason": "missing",
        "message": "file missing",
        "http_status": None,
    }
    assert archive_error_details(TransportFailure("wait token=private")) == {
        "reason": "limited",
        "message": "wait token=[redacted]",
        "http_status": 429,
    }
    assert archive_error_details(TimeoutError("late")) == {
        "reason": "TimeoutError",
        "message": "late",
        "http_status": None,
    }
