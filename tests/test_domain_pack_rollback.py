from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from research_system.runtime.domain_packs.registry import DomainPackRegistry

PACK = "legal_contract"
SOURCE = Path(__file__).resolve().parents[1] / "domain_packs" / PACK


@pytest.fixture
def installed(tmp_path: Path) -> DomainPackRegistry:
    registry = DomainPackRegistry.load(tmp_path / "packs")
    registry.install(SOURCE)
    replacement = tmp_path / "v2"
    shutil.copytree(SOURCE, replacement)
    manifest_path = replacement / "domain.yaml"
    payload = yaml.safe_load(manifest_path.read_text())
    payload["version"] = "0.2.0"
    manifest_path.write_text(yaml.safe_dump(payload, sort_keys=False))
    return registry


def change_pack(registry: DomainPackRegistry, tmp_path: Path, operation: str) -> None:
    if operation == "replace":
        registry.install(tmp_path / "v2", replace=True)
    else:
        registry.uninstall(PACK)


def archive_path(tmp_path: Path) -> Path:
    return tmp_path / "packs" / ".versions" / PACK / "0.1.0"


def assert_original(registry: DomainPackRegistry, tmp_path: Path) -> None:
    assert registry.get(PACK).version == "0.1.0"
    assert (tmp_path / "packs" / PACK / "domain.yaml").read_bytes() == (SOURCE / "domain.yaml").read_bytes()
    assert registry.pack_digest(PACK) == DomainPackRegistry.payload_digest(tmp_path / "packs" / PACK)
    assert not list(tmp_path.glob(".pack-*"))
    assert not list((tmp_path / "packs").glob(".pack-*"))


@pytest.mark.parametrize("operation", ["replace", "uninstall"])
def test_archive_collision_preserves_both_copies(
    installed: DomainPackRegistry, tmp_path: Path, operation: str,
) -> None:
    archive = archive_path(tmp_path)
    archive.mkdir(parents=True)
    (archive / "existing.txt").write_bytes(b"already archived")
    with pytest.raises(ValueError, match=r"archived Pack version already exists: legal_contract@0\.1\.0"):
        change_pack(installed, tmp_path, operation)
    assert (archive / "existing.txt").read_bytes() == b"already archived"
    assert list(archive.iterdir()) == [archive / "existing.txt"]
    assert_original(installed, tmp_path)


@pytest.mark.parametrize("operation", ["replace", "uninstall"])
def test_failed_archive_copy_only_removes_partial_output(
    installed: DomainPackRegistry, tmp_path: Path, operation: str,
) -> None:
    archive = archive_path(tmp_path)
    copytree = shutil.copytree
    failure = OSError("archive copy interrupted")

    def interrupt(source: Any, destination: Any, *args: Any, **kwargs: Any) -> Any:
        if destination == archive:
            (archive / "partial").touch()
            raise failure
        return copytree(source, destination, *args, **kwargs)

    with patch.object(shutil, "copytree", side_effect=interrupt), pytest.raises(OSError) as caught:
        change_pack(installed, tmp_path, operation)
    assert caught.value is failure
    assert not archive.exists()
    assert_original(installed, tmp_path)


@pytest.mark.parametrize("interrupt", ["active", "staging"])
def test_interrupted_install_does_not_discard_the_original_directory(
    installed: DomainPackRegistry, tmp_path: Path, interrupt: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rename = Path.replace
    failure = OSError("rename failed")

    def interrupt_rename(source: Path, destination: Path) -> Path:
        active = source == tmp_path / "packs" / PACK
        staging = source.parent.name.startswith(".pack-staging-")
        if (interrupt == "active" and active) or (interrupt == "staging" and staging):
            raise failure
        return rename(source, destination)

    monkeypatch.setattr(Path, "replace", interrupt_rename)
    with pytest.raises(OSError) as caught:
        installed.install(tmp_path / "v2", replace=True)
    assert caught.value is failure
    assert_original(installed, tmp_path)
    assert not archive_path(tmp_path).exists()


def test_secondary_restore_failure_preserves_backup_and_original_exception(
    installed: DomainPackRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    rename = Path.replace
    failure = ValueError("cannot reload catalog")

    def deny_restore(source: Path, destination: Path) -> Path:
        if source.parent.name.startswith(".pack-backup-"):
            raise PermissionError("restore denied")
        return rename(source, destination)

    monkeypatch.setattr(Path, "replace", deny_restore)
    with patch.object(installed, "reload", side_effect=failure), pytest.raises(ValueError) as caught:
        installed.install(tmp_path / "v2", replace=True)
    assert caught.value is failure
    assert "packs.restore_backup failed" in caplog.text
    backups = list(tmp_path.glob(".pack-backup-*/legal_contract"))
    assert len(backups) == 1
    assert (backups[0] / "domain.yaml").read_bytes() == (SOURCE / "domain.yaml").read_bytes()
    assert not archive_path(tmp_path).exists()


def test_initial_install_reload_failure_removes_only_new_destination(tmp_path: Path) -> None:
    registry = DomainPackRegistry.load(tmp_path / "packs")
    failure = ValueError("catalog validation failed")
    with patch.object(registry, "reload", side_effect=failure), pytest.raises(ValueError) as caught:
        registry.install(SOURCE)
    assert caught.value is failure
    assert not (tmp_path / "packs" / PACK).exists()
    assert registry.list() == []
