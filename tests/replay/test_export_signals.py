"""Exercise the offline signal extractor on two isolated V2 strategy assignments."""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from research_system.strategies.backtesting.result_store import json_content_hash
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.contracts import (
    StrategyDocumentV2,
    factor_conditions_template_document,
)
from research_system.strategies.report_conditions import report_condition_calculation
from research_system.strategies.service import OwnerScope, StrategyService
from research_system.strategies.signals import SignalEngineService
from research_system.strategies.trading_calendar import trading_dates
from tests.replay.export_signals import StrategyRef, export_signals

pytest_plugins = ("tests.test_report_condition_backtesting",)


@pytest.fixture
def two_strategies(
    native_backtest: tuple[
        OwnerScope, StrategyBacktestService, dict[str, Any], Callable[[date], str]
    ],
    tmp_path: Path,
) -> tuple[StrategyRef, StrategyRef, list[str]]:
    owner, service, request, add = native_backtest
    db = service.database
    strategies = StrategyService(db, workspace_root=tmp_path)
    factor = strategies.create_strategy(
        owner,
        name="factor",
        document=factor_conditions_template_document().model_dump(mode="json"),
    )
    version = strategies.publish(owner, factor["id"])
    assignment = strategies.create_assignment(
        owner,
        strategy_id=factor["id"],
        fund_code=request["fund_code"],
        fund_name="测试基金",
        mode=request["mode"],
    )
    b = StrategyRef(assignment["id"], version["id"])
    engine = SignalEngineService(db)
    reports = [add(day) for day in trading_dates(date(2026, 8, 3), date(2026, 8, 28))]
    for report_id in reports:
        engine.recompute(owner, assignment_id=b.assignment_id, report_set_id=report_id)
    with (
        closing(db.engine.raw_connection()) as raw,
        closing(sqlite3.connect(tmp_path / "copy.sqlite3")) as copy,
    ):
        raw.driver_connection.backup(copy)
        (a_id,) = copy.execute(
            "SELECT assignment_id FROM daily_report_sets WHERE id=?", (reports[0],)
        ).fetchone()
    return StrategyRef(a_id, request["strategy_version_id"]), b, reports


def test_exports_exact_stored_states_and_full_plan_digests(
    two_strategies: tuple[StrategyRef, StrategyRef, list[str]], tmp_path: Path
) -> None:
    a, b, reports = two_strategies
    backup = tmp_path / "copy.sqlite3"
    output = tmp_path / "signals.json.gz"
    before = backup.read_bytes()
    export_signals(backup, a, b, reports, output)
    data = json.loads(gzip.decompress(output.read_bytes()))
    assert [row["id"] for row in data["reports"]] == reports
    assert len(reports) == 20
    assert data["strategies"]["A"]["expected"] != data["strategies"]["B"]["expected"]
    with closing(sqlite3.connect(backup)) as db:
        for label, ref in (("A", a), ("B", b)):
            records = db.execute(
                """SELECT source_report_set_id, subject_code, state, execution_plan_json
                   FROM trade_signals WHERE strategy_version_id=?""",
                (ref.version_id,),
            )
            assert data["strategies"][label]["expected"] == {
                report_id: {
                    symbol: {
                        "state": state,
                        "execution_plan_hash": json_content_hash(json.loads(plan)),
                    }
                }
                for report_id, symbol, state, plan in records
            }
    assert output.stat().st_mode & 0o222 == 0
    assert backup.read_bytes() == before


def test_refuses_partial_coverage_or_repeated_reports(
    two_strategies: tuple[StrategyRef, StrategyRef, list[str]], tmp_path: Path
) -> None:
    a, b, reports = two_strategies
    backup = tmp_path / "copy.sqlite3"
    output = tmp_path / "signals.json.gz"
    with pytest.raises(ValueError, match="distinct report sets"):
        export_signals(backup, a, b, [reports[0], *reports[:-1]], output)
    with closing(sqlite3.connect(backup)) as db:
        db.execute(
            "DELETE FROM trade_signals WHERE source_report_set_id=? AND strategy_version_id=?",
            (reports[-1], b.version_id),
        )
        db.commit()
    with pytest.raises(ValueError, match="Signal coverage mismatch"):
        export_signals(backup, a, b, reports, output)
    assert not output.exists()


def test_signal_inputs_are_sufficient_for_the_calculator(
    two_strategies: tuple[StrategyRef, StrategyRef, list[str]], tmp_path: Path
) -> None:
    a, b, reports = two_strategies
    output = tmp_path / "signals.json.gz"
    export_signals(tmp_path / "copy.sqlite3", a, b, reports, output)
    data = json.loads(gzip.decompress(output.read_bytes()))
    for strategy in data["strategies"].values():
        document = StrategyDocumentV2.model_validate(strategy["document"])
        for row in data["reports"]:
            report = SimpleNamespace(**row)
            report.as_of_date = date.fromisoformat(row["as_of_date"])
            for node in row["nodes"]:
                calculation = report_condition_calculation(
                    SimpleNamespace(**node), report, document
                )
                expected = strategy["expected"][report.id][node["subject_code"]]
                assert calculation["state"] == expected["state"]
                assert (
                    json_content_hash(calculation["execution_plan"])
                    == expected["execution_plan_hash"]
                )
