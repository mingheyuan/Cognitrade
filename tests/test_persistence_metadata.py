"""Registration order must not affect deployment checks."""

import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import inspect

from research_system.market_data import models as market
from research_system.persistence import Base, market_models, strategy_models
from research_system.strategies import models as strategy
from research_system.strategies.database import (
    REQUIRED_STRATEGY_TABLES,
    StrategyDatabase,
    StrategyDatabaseError,
)


@pytest.mark.parametrize("first", ["market_data", "strategies", "persistence"])
def test_import_order_registers_full_schema(first: str) -> None:
    check = (
        f"import research_system.{first}\n"
        "from research_system.strategies.database import REQUIRED_STRATEGY_TABLES\n"
        "from research_system.strategies.models import Base\n"
        "assert len(REQUIRED_STRATEGY_TABLES) == 36\n"
        "assert REQUIRED_STRATEGY_TABLES == set(Base.metadata.tables)\n"
    )
    subprocess.run([sys.executable, "-c", check], check=True)


def test_original_model_exports_share_metadata() -> None:
    assert strategy.Base is market.Base is Base
    assert strategy.Strategy is strategy_models.Strategy
    assert market.MarketDataSnapshot is market_models.MarketDataSnapshot
    assert len(Base.metadata.tables) == 36
    assert set(Base.metadata.tables) == REQUIRED_STRATEGY_TABLES


def test_strategy_only_database_is_not_ready_and_validation_adds_no_tables(tmp_path: Path) -> None:
    db = StrategyDatabase(f"sqlite:///{tmp_path / 'partial.db'}")
    try:
        tables = [
            table for table in Base.metadata.sorted_tables
            if not table.name.startswith(("market_data_", "report_data_"))
        ]
        assert len(tables) == 20
        Base.metadata.create_all(db.engine, tables=tables)
        before = set(inspect(db.engine).get_table_names())
        health = db.health()
        assert health["ready"] is False
        assert health["required_table_count"] == 36
        assert health["missing_tables"] == sorted(REQUIRED_STRATEGY_TABLES - before)
        with pytest.raises(StrategyDatabaseError, match="market_data_snapshots"):
            db.bootstrap_or_validate(allow_bootstrap=False)
        assert set(inspect(db.engine).get_table_names()) == before
        db.bootstrap_or_validate(allow_bootstrap=True)
        assert db.health()["ready"] is True
    finally:
        db.close()
