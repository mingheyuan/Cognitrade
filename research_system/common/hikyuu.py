"""Local Hikyuu home used by preflight and the signal subprocess."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def prepare_hikyuu_home(runtime_home: Path) -> None:
    """Prepare a local-only Hikyuu home for the governed signal subprocess."""

    hikyuu_root = runtime_home / ".hikyuu"
    hub_cache = hikyuu_root / "hub_cache"
    matplotlib_cache = runtime_home / ".cache" / "matplotlib"
    hub_cache.mkdir(parents=True, exist_ok=True)
    matplotlib_cache.mkdir(parents=True, exist_ok=True)
    database_path = hikyuu_root / "hub.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS hub_repo (
                id INTEGER PRIMARY KEY,
                name VARCHAR UNIQUE,
                hub_type VARCHAR,
                local_base VARCHAR,
                local VARCHAR,
                url VARCHAR,
                branch VARCHAR
            )
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO hub_repo
                (id, name, hub_type, local_base, local, url, branch)
            VALUES (1, 'default', 'local', 'default', ?, '', 'main')
            """,
            (str(hub_cache / "default"),),
        )
        connection.commit()
