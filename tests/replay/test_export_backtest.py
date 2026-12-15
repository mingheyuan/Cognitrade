"""Exporter checks only. These temporary files are never production replay expectations."""

from __future__ import annotations

import gzip
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import pytest

from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.service import OwnerScope
from tests.replay.export_backtest import export_backtest
from tests.replay.export_service import export_service

pytest_plugins = ("tests.test_report_condition_backtesting",)


class AddReport(Protocol):
    def __call__(self, day: date, *, revision: int) -> str: ...


@pytest.fixture
def detached_run(
    native_backtest: tuple[
        OwnerScope, StrategyBacktestService, dict[str, Any], AddReport
    ],
    tmp_path: Path,
) -> dict[str, Any]:
    owner, service, request, add = native_backtest
    add(request["start_date"], revision=1)
    row = service.create(
        owner,
        **request,
        end_date=date(2026, 8, 10),
        initial_cash=1_000_000,
        benchmark={"hs300": False},
        report_policy="existing_only",
    )
    service._executor.shutdown(wait=True)
    completed = service.get(owner, row["id"])
    assert completed["status"] == "completed"
    # The backup contains a later revision that did not exist when the run was executed.
    add(request["start_date"], revision=2)
    with (
        closing(service.database.engine.raw_connection()) as raw,
        closing(sqlite3.connect(tmp_path / "backup.sqlite3")) as destination,
    ):
        raw.driver_connection.backup(destination)
    (tmp_path / "objects").rename(tmp_path / "archive")
    return completed


def test_exports_original_signals_trades_and_metrics(
    detached_run: dict[str, Any], tmp_path: Path
) -> None:
    db = tmp_path / "backup.sqlite3"
    archive = tmp_path / "archive"
    output = tmp_path / "fixture.json"
    with closing(sqlite3.connect(db)) as copy:
        copy.execute("UPDATE daily_report_sets SET assignment_id=NULL")
        copy.commit()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    export_backtest(db, archive, detached_run["id"][:9], output)
    fixture = json.loads(output.read_bytes())
    result = detached_run["result"]
    assert fixture["run_id"] == detached_run["id"]
    assert fixture["result_hash"] == detached_run["result_content_hash"]
    assert fixture["expected"] == {
        "trades": result["trades"],
        "metrics": result["metrics"],
    }
    assert fixture["expected"]["trades"]
    assert fixture["report_set_ids"] == result["report_set_ids"]
    (signal,) = fixture["signals"]
    assert signal["revision"] == 1
    assert signal["execution_plan"] == result["report_execution_plans"][signal["id"]]
    assert (
        fixture["prices"][signal["subject_code"]]["instrument"]
        == result["instruments"][0]
    )
    assert fixture["prices"][signal["subject_code"]]["bars"][0]["date"] == "2026-08-03"
    assert str(tmp_path) not in output.read_text()
    assert output.stat().st_mode & 0o222 == 0
    with pytest.raises(FileExistsError):
        export_backtest(db, archive, detached_run["id"], output)
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE backtest_runs SET status='failed'", "is failed"),
        ("UPDATE backtest_runs SET initial_cash=5", "Run parameters mismatch"),
        ("UPDATE backtest_runs SET metrics_json='{}'", "Metrics mismatch"),
        (
            "UPDATE trade_signals SET content_hash='different' WHERE revision=1",
            "Input snapshot mismatch",
        ),
        (
            "UPDATE trade_signals SET execution_plan_json=json_set(execution_plan_json, '$.entry_fraction', 7)",
            "Execution plan mismatch",
        ),
    ],
)
def test_rejects_inconsistent_copy(
    detached_run: dict[str, Any], tmp_path: Path, statement: str, message: str
) -> None:
    database = tmp_path / "backup.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        db.execute(statement)
        db.commit()
    output = tmp_path / "fixture.json"
    with pytest.raises(ValueError, match=message):
        export_backtest(database, tmp_path / "archive", detached_run["id"], output)
    assert not output.exists()


def test_rejects_corrupted_price_object(
    detached_run: dict[str, Any], tmp_path: Path
) -> None:
    digest = detached_run["result"]["market_data_manifest"]["content_hash"]
    archive = tmp_path / "archive"
    (archive / digest[:2] / f"{digest}.json").write_text("{}")
    output = tmp_path / "fixture.json"
    with pytest.raises(ValueError, match="Object hash mismatch"):
        export_backtest(
            tmp_path / "backup.sqlite3", archive, detached_run["id"], output
        )
    assert not output.exists()


def test_rejects_workspace_symlink_before_connecting(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "workspace", target_is_directory=True)
    with pytest.raises(ValueError, match="workspace"):
        export_backtest(
            link / "source.sqlite3", tmp_path, "01M9TWHPC", tmp_path / "output.json"
        )


def test_service_fixture_limits_revisions_and_omits_storage_identity(
    detached_run: dict[str, Any], tmp_path: Path
) -> None:
    output = tmp_path / "service.json.gz"
    export_service(
        tmp_path / "backup.sqlite3", tmp_path / "archive", detached_run["id"], output
    )
    data = json.loads(gzip.decompress(output.read_bytes()))
    assert [row["revision"] for row in data["reports"]] == [1]
    assert [row["revision"] for row in data["candidates"]] == [1]
    assert data["expected"]["trades"] == detached_run["result"]["trades"]
    assert data["market"]["observations"]
    assert {"user_id", "tenant_id"}.isdisjoint(data["market"])
    assert str(tmp_path) not in json.dumps(data)
