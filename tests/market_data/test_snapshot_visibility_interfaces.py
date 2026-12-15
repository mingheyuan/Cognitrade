from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionRegistry,
)
from research_system.market_data.models import MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import (
    SnapshotResolver,
    observation_errors,
    snapshot_pit_visibility_errors,
)

DAY = date(2026, 11, 16)
CUTOFF = datetime(2026, 11, 16, 8, tzinfo=UTC)


@pytest.mark.parametrize(
    "dimensions",
    [
        ("2_kline",),
        ("9_futures", "8_materials"),
        ("9_futures", "8_materials", "0_basic"),
    ],
)
def test_dependency_order_does_not_reorder_coverage(dimensions: tuple[str, ...]) -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.list_snapshots.return_value = []
    registry = DimensionRegistry(
        [
            DEFAULT_DIMENSION_REGISTRY.get(name).model_copy(update={"ordinal": ordinal})
            for ordinal, name in enumerate(dimensions)
        ],
        contract_version="custom",
    )
    result = SnapshotResolver(repo, registry=registry).coverage(
        "600519", "CN_EQUITY", DAY, CUTOFF, now=CUTOFF
    )
    assert [item.dimension for item in result.dimensions] == list(dimensions)
    assert result.expected_dimension_count == len(dimensions)
    assert result.gap_count == len(dimensions)
    expected: list[str] = [name for name in ("0_basic", "8_materials") if name in dimensions]
    expected.extend(name for name in dimensions if name not in expected)
    queries = repo.list_snapshots.call_args_list
    assert [call.kwargs["dimension"] for call in queries if "cutoff_at" in call.kwargs] == expected
    assert [call.kwargs["dimension"] for call in queries if "cutoff_at" not in call.kwargs] == expected


def test_projection_and_orm_respect_the_same_visibility_window() -> None:
    repo = Mock(spec=MarketDataRepository)
    data = {
        "id": "s",
        "status": "available",
        "dimension": "2_kline",
        "as_of_date": DAY,
        "published_at": CUTOFF,
        "observed_at": CUTOFF + timedelta(minutes=1),
        "evidence_grade": "B",
        "exchange_timezone": "Asia/Shanghai",
        "payload_json": {},
        "query_manifest_json": {},
    }
    projection = SimpleNamespace(**data)
    row = MarketDataSnapshot(**data)
    proof = SimpleNamespace(
        published_at=CUTOFF, observed_at=CUTOFF + timedelta(minutes=5), grade="B", immutable_proof=True
    )
    for snapshot in (projection, row):
        assert (
            snapshot_pit_visibility_errors(repo, snapshot, CUTOFF, evidence=[proof], series_points=[]) == []
        )
        assert snapshot_pit_visibility_errors(repo, snapshot, CUTOFF, evidence=[], series_points=[]) == [
            "snapshot was not observable by cutoff"
        ]
    repo.list_snapshot_evidence.assert_not_called()
    repo.list_snapshot_series_points.assert_not_called()


def test_immutable_proof_does_not_allow_late_publication() -> None:
    snapshot = SimpleNamespace(published_at=CUTOFF, observed_at=CUTOFF, evidence_grade="B")
    proof = SimpleNamespace(published_at=CUTOFF, observed_at=CUTOFF, grade="B", immutable_proof=True)
    point = SimpleNamespace(published_at=CUTOFF + timedelta(days=1), observed_at=CUTOFF + timedelta(days=1))
    assert observation_errors(snapshot, CUTOFF, [proof], [point]) == [
        "snapshot series point was published after cutoff"
    ]
