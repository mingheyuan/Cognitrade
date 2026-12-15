"""Session management for the shared strategy and market-data schema."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from sqlite3 import Connection as SQLiteConnection
from threading import RLock, local
from typing import cast

from sqlalchemy import Engine, create_engine, event, inspect
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from research_system.configuration import Settings
from research_system.persistence import Base

REQUIRED_STRATEGY_TABLES = frozenset(
    table.name for table in Base.metadata.sorted_tables
)


class StrategyDatabaseError(RuntimeError):
    pass


class _SessionState(local):
    write_depth = 0
    parent: Session | None = None


def resolve_database_url(settings: Settings) -> str:
    configured = settings.cognitrade_database_url
    if configured and (url := configured.strip()):
        return url
    path = Path(settings.workspace_root) / "cognitrade.sqlite3"
    return f"sqlite:///{path}"


class StrategyDatabase:
    def __init__(self, database_url: str, *, echo: bool = False) -> None:
        self.database_url = str(database_url)
        engine_options: dict[str, object] = {
            "future": True,
            "pool_pre_ping": True,
            "echo": echo,
        }
        if self.database_url.startswith("sqlite"):
            engine_options["connect_args"] = {
                "check_same_thread": False,
                "timeout": 60,
            }
            if self.database_url in {"sqlite://", "sqlite:///:memory:"}:
                engine_options["poolclass"] = StaticPool
        self.engine: Engine = create_engine(self.database_url, **engine_options)
        self._state = _SessionState()
        self._shared_connection = isinstance(self.engine.pool, StaticPool)
        self._session_guard = RLock() if self._shared_connection else nullcontext()
        if self.is_sqlite:
            event.listen(self.engine, "connect", self._configure_sqlite)
        self._sessions = sessionmaker(
            bind=self.engine, class_=Session, expire_on_commit=False, autoflush=False
        )
        if self.is_sqlite and not self._shared_connection:
            # Keep pysqlite's default transaction behavior on the regular pool.
            self._write_engine = create_engine(self.database_url, **engine_options)
            event.listen(self._write_engine, "connect", self._configure_sqlite_writer)
            event.listen(
                self._write_engine,
                "begin",
                lambda conn: conn.exec_driver_sql("BEGIN IMMEDIATE"),
            )
            self._write_sessions = sessionmaker(
                bind=self._write_engine,
                class_=Session,
                expire_on_commit=False,
                autoflush=False,
            )
        else:
            self._write_engine = self.engine
            self._write_sessions = self._sessions

    @staticmethod
    def _configure_sqlite(connection: SQLiteConnection, _record: object) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=60000")
        if str(cursor.execute("PRAGMA database_list").fetchone()[2] or "") not in {
            "",
            ":memory:",
        }:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA cache_size=-32000")
        cursor.close()

    def _configure_sqlite_writer(
        self, connection: SQLiteConnection, record: object
    ) -> None:
        self._configure_sqlite(connection, record)
        connection.isolation_level = None

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def create_schema(self) -> None:
        Base.metadata.create_all(self.engine)

    def bootstrap_or_validate(self, *, allow_bootstrap: bool) -> None:
        existing = set(inspect(self.engine).get_table_names())
        if allow_bootstrap and self.is_sqlite:
            # SQLite development/test databases can already contain the legacy
            # strategy tables while missing tables introduced by a later
            # metadata revision (for example the market-data center). Running
            # create_all is idempotent and fills those additive gaps.
            self.create_schema()
            existing = set(inspect(self.engine).get_table_names())
        if REQUIRED_STRATEGY_TABLES.issubset(existing):
            columns = {
                row["name"] for row in inspect(self.engine).get_columns("trade_signals")
            }
            if "execution_plan_json" not in columns:
                raise StrategyDatabaseError(
                    "策略数据库缺少 trade_signals.execution_plan_json，请先执行 Alembic upgrade head"
                )
            return
        missing = ", ".join(sorted(REQUIRED_STRATEGY_TABLES - existing))
        raise StrategyDatabaseError(
            f"策略数据库尚未迁移，缺少表：{missing}。请先执行 Alembic upgrade head。"
        )

    def health(self) -> dict[str, object]:
        tables = set(inspect(self.engine).get_table_names())
        missing = sorted(REQUIRED_STRATEGY_TABLES - tables)
        missing_columns = []
        if "trade_signals" in tables:
            columns = {
                row["name"] for row in inspect(self.engine).get_columns("trade_signals")
            }
            if "execution_plan_json" not in columns:
                missing_columns.append("trade_signals.execution_plan_json")
        return {
            "dialect": self.engine.dialect.name,
            "ready": not missing and not missing_columns,
            "table_count": len(tables),
            "required_table_count": len(REQUIRED_STRATEGY_TABLES),
            "missing_tables": missing,
            "missing_columns": missing_columns,
        }

    @contextmanager
    def session(self) -> Iterator[Session]:
        # Keep nested work on the current writer or shared StaticPool connection.
        with self._session_guard:
            parent = self._state.parent
            if parent is not None and parent.in_transaction():
                connection = parent.connection()
                # In-memory pysqlite can defer BEGIN until the first DML. A
                # savepoint released before then would commit independently.
                if (
                    self._shared_connection
                    and self._state.write_depth
                    and not cast(
                        SQLiteConnection, connection.connection.driver_connection
                    ).in_transaction
                ):
                    connection.exec_driver_sql("BEGIN")
                session = self._sessions(
                    bind=connection, join_transaction_mode="create_savepoint"
                )
            elif self._state.write_depth:
                session = self._write_sessions()
            else:
                session = self._sessions()
            if self._shared_connection or self._state.write_depth:
                self._state.parent = session
            try:
                with ExitStack() as rollback:
                    rollback.callback(session.rollback)
                    if self._state.write_depth:
                        # A nested session may issue the writer's first statement.
                        session.begin()
                    yield session
                    session.commit()
                    rollback.pop_all()
            finally:
                self._state.parent = parent
                session.close()

    @contextmanager
    def write_session(self) -> Iterator[Session]:
        self._state.write_depth += 1
        try:
            with self.session() as session:
                yield session
        finally:
            self._state.write_depth -= 1

    def close(self) -> None:
        self.engine.dispose()
        if self._write_engine is not self.engine:
            self._write_engine.dispose()


__all__ = [
    "REQUIRED_STRATEGY_TABLES",
    "StrategyDatabase",
    "StrategyDatabaseError",
    "resolve_database_url",
]
