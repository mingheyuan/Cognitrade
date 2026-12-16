import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from research_system.strategies.database import StrategyDatabase
from research_system.strategies.legacy_index import MIGRATION_ID, index_legacy_objects
from research_system.strategies.migration_backup import backup_migration_state
from research_system.strategies.models import ArtifactObjectRef


def test_backup_location_is_returned_only_to_the_caller(tmp_path: Path) -> None:
    item = tmp_path / "runs" / "one" / "request.json"
    item.parent.mkdir(parents=True)
    data = '{"value":"测试"}'.encode()
    item.write_bytes(data)
    item.with_name("ignored.json").write_text("{}", encoding="utf-8")
    result = backup_migration_state(tmp_path, database_url="sqlite:///:memory:")
    path = Path(result["manifest_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "manifest_path" not in stored
    assert stored == {
        key: value for key, value in result.items() if key != "manifest_path"
    }
    assert result["database"] == {"dialect": "sqlite", "status": "not_applicable"}
    assert result["workspace_index"] == {
        "status": "backed_up",
        "file_count": 1,
        "files": [
            {
                "relative_path": "runs/one/request.json",
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
    }
    assert (
        path.parent / "workspace_index" / "runs" / "one" / "request.json"
    ).read_bytes() == data


def test_missing_database_is_reported_without_creating_a_source_file(
    tmp_path: Path,
) -> None:
    source = tmp_path / "not-created.sqlite3"
    result = backup_migration_state(tmp_path, database_url=f"sqlite:///{source}")
    assert result["database"] == {
        "dialect": "sqlite",
        "status": "source_missing",
        "source": str(source.resolve()),
    }
    assert not source.exists()


def test_legacy_marker_preserves_earlier_fields_without_inventing_counts(
    tmp_path: Path,
) -> None:
    marker = tmp_path / ".migrations" / f"{MIGRATION_ID}.json"
    marker.parent.mkdir()
    original = '{"migration_id":"earlier","indexed_files":3,"custom":"keep"}'
    marker.write_text(original, encoding="utf-8")
    db = StrategyDatabase("sqlite:///:memory:")
    try:
        report = index_legacy_objects(db, workspace_root=tmp_path)
    finally:
        db.close()
    assert report == {
        "migration_id": MIGRATION_ID,
        "indexed_files": 3,
        "custom": "keep",
        "workspace_root": str(tmp_path.resolve()),
        "already_completed": True,
    }
    assert marker.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("dry_run", [True, False])
def test_overlapping_artifact_and_object_roots_count_the_file_once(
    tmp_path: Path, dry_run: bool
) -> None:
    item = tmp_path / "runs" / "r" / "artifacts" / "a.json"
    item.parent.mkdir(parents=True)
    item.write_bytes(b"{}")
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        report = index_legacy_objects(
            db, workspace_root=tmp_path, object_store_root=item.parent, dry_run=dry_run
        )
        with db.session() as session:
            count = session.scalar(select(func.count(ArtifactObjectRef.id)))
    finally:
        db.close()
    assert count == int(not dry_run)
    assert report["scanned_files"] == report["indexed_files"] == 1
    assert report["existing_files"] == report["missing_files"] == 0
    assert report["bytes_indexed"] == 2
    assert report["dry_run"] is dry_run
    assert (tmp_path / ".migrations" / f"{MIGRATION_ID}.json").exists() is not dry_run
