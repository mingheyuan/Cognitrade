"""Market and strategy writes use the same transaction boundaries."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from research_system.configuration import Settings
from research_system.persistence import database, strategy_models
from research_system.strategies import database as strategy


def test_strategy_database_exports() -> None:
    assert strategy.StrategyDatabase is database.StrategyDatabase
    assert strategy.StrategyDatabaseError is database.StrategyDatabaseError
    assert strategy.REQUIRED_STRATEGY_TABLES is database.REQUIRED_STRATEGY_TABLES
    assert strategy.resolve_database_url is database.resolve_database_url


def test_explicit_and_workspace_database_urls(tmp_path: Path) -> None:
    with patch.dict(os.environ, {}, clear=True):
        settings = Settings.from_env(tmp_path)
    assert database.resolve_database_url(settings) == f"sqlite:///{tmp_path / 'workspace/cognitrade.sqlite3'}"
    settings.cognitrade_database_url = "  sqlite:///:memory:  "
    assert database.resolve_database_url(settings) == "sqlite:///:memory:"
    assert not settings.workspace_root.exists()


def cancel_outer_write(db: database.StrategyDatabase) -> None:
    with db.write_session():
        with db.session() as session:
            session.add(strategy_models.Strategy(tenant_id="org", user_id="user", name="draft"))
        raise ValueError("cancel write")


@pytest.mark.parametrize("storage", ["memory", "file"])
def test_outer_rollback_reverts_completed_savepoint(tmp_path: Path, storage: str) -> None:
    url = "sqlite://" if storage == "memory" else f"sqlite:///{tmp_path / 'test.db'}"
    db = database.StrategyDatabase(url)
    try:
        db.create_schema()
        with pytest.raises(ValueError, match="cancel write"):
            cancel_outer_write(db)
        with db.session() as session:
            assert session.scalar(select(strategy_models.Strategy.id)) is None
        with db.write_session() as session:
            session.add(strategy_models.Strategy(tenant_id="org", user_id="user", name="final"))
        with db.session() as session:
            assert list(session.scalars(select(strategy_models.Strategy.name))) == ["final"]
    finally:
        db.close()
