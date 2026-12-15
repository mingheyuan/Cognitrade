"""Archive budget precedence and failure codes at the injected provider boundary."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from research_system.configuration.settings import Settings
from research_system.market_data.collection_archive import (
    CollectionArchive,
    archive_failure_code,
)


def test_formal_limits_come_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        provider_policy_path=tmp_path / "policy", data_sources_path=tmp_path / "sources",
        mcp_servers_path=tmp_path / "servers", workspace_root=tmp_path, runs_root=tmp_path / "runs",
        reports_root=tmp_path / "reports", memory_root=tmp_path / "memory", config_root=tmp_path / "config",
        domain_packs_root=tmp_path / "domains",
    )
    monkeypatch.setenv("UZI_RESEARCH_ARCHIVE_PER_SYMBOL_SECONDS", "125.5")
    monkeypatch.setenv("UZI_RESEARCH_ARCHIVE_MAX_SECONDS", "1200")
    for config in (None, settings):
        archive = CollectionArchive(Mock(settings=config))
        assert archive.budget_seconds(1) == 600
        assert archive.budget_seconds(6) == 753
        assert archive.budget_seconds(10) == 1200


def test_external_limits_keep_precedence_and_independent_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UZI_RESEARCH_ARCHIVE_PER_SYMBOL_SECONDS", "100")
    monkeypatch.setenv("UZI_RESEARCH_ARCHIVE_MAX_SECONDS", "2000")
    settings = SimpleNamespace(research_archive_per_symbol_seconds="250")
    archive = CollectionArchive(Mock(settings=settings))
    assert archive.budget_seconds(6) == 1500
    assert archive.budget_seconds(10) == 2000
    settings.research_archive_max_seconds = 900
    assert archive.budget_seconds(6) == 900
    settings.research_archive_per_symbol_seconds = None
    settings.research_archive_max_seconds = "bad"
    assert archive.budget_seconds(6) == 2160
    assert archive.budget_seconds(12) == 3600


def test_external_failure_code_preserves_value_and_type() -> None:
    class ArchiveError(Exception):
        code = 429

    assert archive_failure_code(ArchiveError()) == 429
    assert archive_failure_code(TimeoutError()) == "TimeoutError"
