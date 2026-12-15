"""Publication timestamps, historical proof and ordered link selection."""

from datetime import UTC, date, datetime

import pytest

from research_system.market_data.contracts import EvidenceGrade, SnapshotIngestInput
from research_system.market_data.uzi_adapter import UziSnapshotAdapter


def _adapt(
    links: list[dict[str, object]], day: date, *, historical: bool
) -> SnapshotIngestInput:
    snapshot: dict[str, object] = {
        "snapshot_type": "sentiment",
        "quality_status": "available",
        "retrieved_at": "2026-08-20T10:00:00+08:00",
        "facts": {"items": links, "sentiment_data_available": True},
        "source": {
            "source_id": "archive",
            "time_zone": "UTC+02:00",
            "chain_position": 3,
        },
    }
    if historical:
        snapshot["historical_reconstruction"] = {
            "safe": True,
            "requested_as_of_date": day.isoformat(),
            "strategy": "published_archive",
        }
    return UziSnapshotAdapter().adapt(
        snapshot,
        symbol="600519.SH",
        market="cn_equity",
        exchange_timezone="Asia/Shanghai",
        as_of_date=day,
    )


@pytest.mark.parametrize(
    ("fields", "expected", "basis"),
    [
        (
            {"published_at": "2026-08-19Z"},
            "2026-08-18T22:00:00+00:00",
            "source_local:UTC+02:00",
        ),
        (
            {"date": "2026-08-20T01:30Z", "tz": "Unknown"},
            "2026-08-20T01:30:00+00:00",
            "timestamp_offset",
        ),
        (
            {"published_at": "invalid", "报告日期": "2026-08-19", "tz": "-0530"},
            "2026-08-19T05:30:00+00:00",
            "source_local:-0530",
        ),
        (
            {"公告日期": "2026-08-20 04:00"},
            "2026-08-20T02:00:00+00:00",
            "source_local:UTC+02:00",
        ),
    ],
)
def test_link_time_keeps_field_and_offset_precedence(
    fields: dict[str, object], expected: str, basis: str
) -> None:
    row = _adapt(
        [{"pdf": "https://www.sse.com.cn/item.pdf", **fields}],
        date(2026, 8, 20),
        historical=False,
    )
    (proof,) = row.evidence
    assert row.source_priority == 13
    assert proof.provider == "archive"
    assert proof.grade == EvidenceGrade.A
    assert proof.immutable_proof is False
    assert proof.published_at.isoformat() == expected
    assert proof.metadata["published_at_basis"] == basis


def test_invalid_link_counts_towards_the_twenty_row_limit() -> None:
    links: list[dict[str, object]] = [
        {"link": f"https://example.test/{index}", "date": "2026-08-19"}
        for index in range(21)
    ]
    links[0]["date"] = "2026-08-21"
    row = _adapt(links, date(2026, 8, 20), historical=False)
    assert [proof.source_url for proof in row.evidence] == [
        f"https://example.test/{index}" for index in range(1, 20)
    ]
    assert any("evidence row 0" in error for error in row.validation["semantic_errors"])
    assert all(proof.grade == EvidenceGrade.C for proof in row.evidence)


def test_historical_proof_covers_structured_observations_only() -> None:
    link = "https://www.sse.com.cn/report"
    row = _adapt(
        [{"url": link, "published_at": "2026-08-18"}],
        date(2026, 8, 19),
        historical=True,
    )
    (proof,) = row.evidence
    assert proof.grade == EvidenceGrade.B
    assert proof.immutable_proof is True
    assert proof.source_url is None
    assert (
        proof.published_at
        == row.published_at
        == datetime(2026, 8, 19, 15, 59, 59, 999999, tzinfo=UTC)
    )
    assert row.payload["raw"]["items"][0]["url"] == link


def test_bad_publication_fields_preserve_their_order_for_audit() -> None:
    row = _adapt(
        [
            {
                "url": "https://www.sse.com.cn/item",
                "date": "2026-02-30",
                "published_at": "invalid",
            }
        ],
        date(2026, 8, 20),
        historical=False,
    )
    (proof,) = row.evidence
    assert proof.source_kind == "search"
    assert proof.grade == EvidenceGrade.C
    assert (
        "evidence row 0 has unparseable publication time field(s): published_at, date"
        in row.validation["semantic_errors"]
    )
