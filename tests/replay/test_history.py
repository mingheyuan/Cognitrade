"""Replay the frozen 020464 report period with no external state."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from research_system.market_data.uzi_gate import (
    evaluate_uzi_collection_gate,
    native_snapshot_usable,
)
from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.result_store import json_content_hash
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.contracts import BacktestMode, StrategyDocumentV2
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.report_conditions import report_condition_calculation
from research_system.strategies.service import OwnerScope
from tests.test_report_condition_backtesting import NoTechnicalSignals

DIGESTS = {
    "gate": "5f8f6c35912a90eee134d54ba89ef4994fbbc9a4696ab83c7caea40249b989c3",
    "signals": "15b2c895f9d0e6947c9874057068bbfc2b94cbd4f653f88906eceb2f9b3f958f",
    "service-A": "cf38dc32ab80a38cdb431b6a643e157fff6ee43fc5ba7d9f663c4ad5419d36f7",
    "service-B": "9e955507d8dc20127f9b490312b0cd711905ec9dcdccd72e55f8569d0a3c161e",
    "service-wave1-b": "f8acb7ede945d7c1f6d8dd3c74a4e22f59ac0a0e4e3f80cfa506ad90faa06475",
}


def read_fixture(name: str) -> dict[str, Any]:
    data = (Path(__file__).parent / "fixtures" / f"{name}.json.gz").read_bytes()
    assert hashlib.sha256(data).hexdigest() == DIGESTS[name]
    return json.loads(gzip.decompress(data))


def test_daily_uzi_slots_and_gate() -> None:
    daily: Counter[str] = Counter()
    errors = []
    for case in read_fixture("gate")["bundles"]:
        rows = {key: SimpleNamespace(**row) for key, row in case["snapshots"].items()}
        expected = case["expected"]
        ready = sorted(key for key, row in rows.items() if native_snapshot_usable(row))
        result = evaluate_uzi_collection_gate(
            rows, profile=expected["profile"], market=case["market"]
        )
        actual = {
            "ready_count": len(ready),
            "ready_slots": ready,
            "profile": result["profile"],
            "gate_passed": result["gate_passed"],
            "critical_count": result["critical_count"],
        }
        if actual != expected:
            errors.append((case["as_of_date"], case["symbol"], actual, expected))
        daily[case["as_of_date"]] += len(ready)
    assert not errors
    assert len(daily) == 20
    assert daily.total() == 4166


@pytest.mark.parametrize("strategy", ["A", "B"])
def test_final_report_signals(strategy: str) -> None:
    data = read_fixture("signals")
    version = data["strategies"][strategy]
    document = StrategyDocumentV2.model_validate(version["document"])
    assert len(data["reports"]) == 20
    for record in data["reports"]:
        report = SimpleNamespace(**record)
        report.as_of_date = date.fromisoformat(report.as_of_date)
        assert len(report.nodes) == 10
        for node in report.nodes:
            expected = version["expected"][report.id][node["subject_code"]]
            actual = report_condition_calculation(
                SimpleNamespace(**node), report, document
            )
            key = (report.as_of_date, node["subject_code"])
            assert actual["state"] == expected["state"], key
            assert (
                json_content_hash(actual["execution_plan"])
                == expected["execution_plan_hash"]
            ), key


def seed_backtest(
    database: StrategyDatabase, owner: OwnerScope, data: dict[str, Any]
) -> None:
    database.create_schema()
    account = {"tenant_id": owner.tenant_id, "user_id": owner.user_id}
    strategy = data["strategy"]
    assignment = data["assignment"]
    with database.write_session() as session:
        session.add(Strategy(**account, id=strategy["id"], name="020464 replay"))
        session.flush()
        session.add(
            StrategyVersion(
                id=strategy["version_id"],
                strategy_id=strategy["id"],
                version_number=assignment["version_number"],
                document_json=data["document"],
                content_hash=strategy["content_hash"],
                published_by="replay",
            )
        )
        session.flush()
        session.add(
            StrategyAssignment(
                **account,
                id=data["assignment_id"],
                fund_code=data["fund_code"],
                fund_name=assignment["fund_name"],
                strategy_id=strategy["id"],
                active_version_id=strategy["version_id"],
                effective_from=date.fromisoformat(assignment["effective_from"]),
                mode=assignment["mode"],
            )
        )
        for row in data["reports"]:
            session.add(
                DailyReportSet(
                    **account,
                    fund_code=data["fund_code"],
                    **parse_dates(row, ("as_of_date", "effective_date")),
                )
            )
        session.flush()
        session.add_all(DailyReportNode(**account, **row) for row in data["holdings"])
        for row in data["candidates"]:
            session.add(
                TradeSignal(
                    **account,
                    strategy_version_id=strategy["version_id"],
                    assignment_id=data["assignment_id"],
                    **parse_dates(
                        row, ("as_of_date", "effective_from", "expires_after")
                    ),
                )
            )


def parse_dates(row: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {**row, **{key: date.fromisoformat(row[key]) for key in keys}}


@pytest.mark.parametrize("name", ["service-wave1-b", "service-A", "service-B"])
def test_frozen_backtest(name: str, tmp_path: Path) -> None:
    data = read_fixture(name)
    if name == "service-wave1-b":
        assert data["run_id"].startswith("01M9TWHPC")
    owner = OwnerScope("replay-tenant", "replay-user", "replay")
    with closing(StrategyDatabase("sqlite:///:memory:")) as db:
        seed_backtest(db, owner, data)
        with closing(
            StrategyBacktestService(
                db,
                market_data_gateway=MarketDataGateway(),
                object_store_root=tmp_path,
                signal_core=NoTechnicalSignals(),
                recover=False,
            )
        ) as service:
            market = service.result_store.put_json(
                {
                    **data["market"],
                    "tenant_id": owner.tenant_id,
                    "user_id": owner.user_id,
                }
            )
            run = service.create(
                owner,
                strategy_version_id=data["strategy"]["version_id"],
                fund_code=data["fund_code"],
                mode=BacktestMode(data["assignment"]["mode"]),
                start_date=date.fromisoformat(data["period"]["start"]),
                end_date=date.fromisoformat(data["period"]["end"]),
                market_data_manifest_hash=market.content_hash,
                initial_cash=data["initial_cash"],
                benchmark=data["benchmark"],
                report_policy=data["report_policy"],
            )
            service._executor.shutdown(wait=True)
            actual = service.get(owner, run["id"])
    assert actual["status"] == "completed", actual["error_summary"]
    assert actual["input_snapshot_hash"] == data["input_hash"]
    assert actual["result"]["trades"] == data["expected"]["trades"]
    assert actual["result"]["metrics"] == data["expected"]["metrics"]
