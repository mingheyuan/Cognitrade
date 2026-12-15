import sqlite3
from contextlib import closing
from pathlib import Path

from research_system.common.hikyuu import prepare_hikyuu_home
from research_system.strategies.backtesting import hikyuu_signal_engine


def test_signal_subprocess_and_preflight_share_home_setup() -> None:
    assert hikyuu_signal_engine.prepare_hikyuu_home is prepare_hikyuu_home


def test_local_home_initialization_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "runtime home"
    prepare_hikyuu_home(home)
    prepare_hikyuu_home(home)
    hub = home / ".hikyuu"
    assert (home / ".cache" / "matplotlib").is_dir()
    assert (hub / "hub_cache").is_dir()
    with closing(sqlite3.connect(hub / "hub.db")) as connection:
        assert connection.execute(
            "SELECT id, name, hub_type, local_base, local, url, branch FROM hub_repo"
        ).fetchall() == [
            (
                1,
                "default",
                "local",
                "default",
                str(hub / "hub_cache" / "default"),
                "",
                "main",
            )
        ]
