from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from domain_packs.finance_ashare.tools.snapshots.cache import SnapshotCache
from domain_packs.finance_ashare.tools.snapshots.quality import (
    normalize_json_value,
    parse_snapshot_quality,
)


@pytest.fixture
def cache() -> SnapshotCache:
    return SnapshotCache({"chain": "5_chain", "market": "0_basic"}, lambda kind: kind == "chain")


def test_partition_identity_is_ascii_escaped_and_profile_specific(cache: SnapshotCache, tmp_path: Path) -> None:
    context = cache.context(snapshot_type="notice", target=" 公开材料 ", profile=" DEEP ")
    assert context == {
        "cache_layer": "provider_raw", "domain_id": "finance_ashare", "artifact_type": "snapshot",
        "snapshot_type": "notice", "provider": "cninfo", "schema_version": "1", "target": "公开材料",
        "profile": "deep",
    }
    digest = hashlib.sha256(json.dumps(context, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    path = cache.path(cache_root=tmp_path, snapshot_type="notice", target="公开材料", profile="deep")
    assert path == tmp_path / "finance_ashare" / "snapshot_partitions" / f"{digest}.json"
    assert path != cache.path(cache_root=tmp_path, snapshot_type="notice", target="公开材料", profile=None)


def test_resume_cache_preserves_actual_profile_and_normalizes_values(cache: SnapshotCache, tmp_path: Path) -> None:
    data = {"facts": {"日期": date(2026, 11, 12), "price": Decimal("13.57")}}
    cache.save(cache_root=tmp_path, snapshot_type="chain", target="600519", profile="Light", snapshot=data)
    result = cache.load(cache_root=tmp_path, snapshot_type="chain", target="600519", profile="deep")
    assert result == {"facts": {"日期": "2026-11-12", "price": 13.57}}
    payload = json.loads(next(tmp_path.rglob("*.json")).read_text())
    assert payload["profile"] == "light"
    assert payload["cache_context"]["profile"] == ""
    assert "uzi-3.9.4-native-raw-v1" in payload["schema_version"]
    assert isinstance(data["facts"]["日期"], date)


@pytest.mark.parametrize("expiry", ["2011-01-01T00:00:00", "2011-01-01T00:00:00+08:00"])
def test_expired_partition_requires_explicit_resume(cache: SnapshotCache, tmp_path: Path, expiry: str) -> None:
    cache.save(cache_root=tmp_path, snapshot_type="market", target="600519", profile=None, snapshot={"value": 1})
    path = next(tmp_path.rglob("*.json"))
    payload = json.loads(path.read_text())
    payload["expires_at"] = expiry
    path.write_text(json.dumps(payload))
    assert cache.load(cache_root=tmp_path, snapshot_type="market", target="600519", profile=None) is None
    assert cache.load(cache_root=tmp_path, snapshot_type="market", target="600519",
                      profile=None, allow_expired=True) == {"value": 1}


@pytest.mark.parametrize(("key", "value"), [
    ("cache_layer", "report"), ("cache_context", {}), ("snapshot", []),
    ("snapshot", {"degraded": True}), ("snapshot", {"facts": {"availability": "no_data"}}),
    ("expires_at", "invalid"),
])
def test_unusable_partitions_cannot_be_resumed(
    cache: SnapshotCache, tmp_path: Path, key: str, value: object, caplog: pytest.LogCaptureFixture
) -> None:
    cache.save(cache_root=tmp_path, snapshot_type="chain", target="600519", profile=None, snapshot={"value": 1})
    path = next(tmp_path.rglob("*.json"))
    payload = json.loads(path.read_text())
    payload[key] = value
    path.write_text(json.dumps(payload))
    assert cache.load(cache_root=tmp_path, snapshot_type="chain", target="600519",
                      profile=None, allow_expired=True) is None
    if key == "expires_at":
        assert "snapshot cache expiry invalid type=ValueError" in caplog.text


def test_quality_order_and_datetime_precision() -> None:
    assert parse_snapshot_quality({"quality_status": "RATE_LIMITED", "status": "no_data"}) == "rate_limited"
    assert parse_snapshot_quality({"status": "available", "degraded": True}) == "degraded"
    instant = datetime(2026, 11, 12, 9, 15, 37, 990, tzinfo=UTC)
    assert normalize_json_value([instant, float("inf"), Decimal("NaN")]) == [instant.isoformat(), None, None]
