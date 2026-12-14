"""Extract one frozen V2 run from a detached SQLite backup and its copied objects."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Json

from research_system.strategies.backtesting.result_store import (
    ContentAddressedResultStore,
    canonical_json_bytes,
    json_content_hash,
)
from research_system.strategies.contracts import strategy_content_hash


class BacktestColumns(BaseModel):
    schema_version: Literal["0"]
    request: Json[dict[str, Any]]
    metrics: Json[dict[str, Any]]

    @classmethod
    def parse_legacy_v0(cls, row: sqlite3.Row) -> BacktestColumns:
        # V2 results reference unversioned request and metrics columns.
        return cls(
            schema_version="0", request=row["request_json"], metrics=row["metrics_json"]
        )


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(extra="allow")
    schema_version: Literal["1"]
    subject_code: str
    source_report_set_id: str


class BacktestResult(BaseModel):
    schema_version: Literal["2"]
    assignment_id: str
    strategy: dict[str, str]
    fund_code: str
    mode: str
    period: dict[str, str]
    instruments: list[dict[str, Any]]
    market_data_manifest: dict[str, Any]
    market_data_hashes: dict[str, str]
    report_set_ids: list[str]
    report_execution_plans: dict[str, ExecutionPlan]
    trades: list[dict[str, Any]]
    metrics: dict[str, Any]


class PriceManifest(BaseModel):
    schema_version: Literal["1"]
    purpose: Literal["report_condition_backtest_prices"]
    tenant_id: str
    user_id: str
    period: dict[str, str]
    observations: dict[str, dict[str, Any]]


def offline_path(path: Path) -> Path:
    if any(part.casefold() == "workspace" for part in path.parts):
        raise ValueError("Use detached files outside workspace")
    resolved = path.resolve()
    if any(part.casefold() == "workspace" for part in resolved.parts):
        raise ValueError("Path resolves inside workspace")
    return resolved


def read_object(root: Path, digest: str) -> dict[str, Any]:
    # Stored URIs can still point to the original machine's live object store.
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError(f"Invalid object digest: {digest!r}")
    path = offline_path(root / digest[:2] / f"{digest}.json")
    if not path.is_relative_to(root):
        raise ValueError(f"Object outside backup: {digest}")
    payload = ContentAddressedResultStore.get_json(str(path))
    if json_content_hash(payload) != digest:
        raise ValueError(f"Object hash mismatch: {digest}")
    return payload


def select_run(db: sqlite3.Connection, prefix: str) -> sqlite3.Row:
    if not prefix:
        raise ValueError("Supply the run ID or a unique prefix")
    rows = db.execute(
        """SELECT id, tenant_id, user_id, status, strategy_id, strategy_version_id,
                  strategy_content_hash, fund_code, mode, start_date, end_date,
                  initial_cash, request_json, input_snapshot_hash, result_content_hash,
                  metrics_json
           FROM backtest_runs WHERE substr(id, 1, length(?)) = ? LIMIT 2""",
        (prefix, prefix),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"Expected exactly one run for {prefix!r}")
    run = rows[0]
    if run["status"] != "completed":
        raise ValueError(f"Run {run['id']} is {run['status']}")
    return run


def read_strategy(
    db: sqlite3.Connection, run: sqlite3.Row, result: BacktestResult
) -> dict[str, Any]:
    version = db.execute(
        "SELECT document_json, content_hash FROM strategy_versions WHERE id=? AND strategy_id=?",
        (run["strategy_version_id"], run["strategy_id"]),
    ).fetchone()
    if version is None:
        raise ValueError(f"Missing strategy version for {run['id']}")
    document = json.loads(version["document_json"])
    if not (
        strategy_content_hash(document)
        == version["content_hash"]
        == run["strategy_content_hash"]
    ):
        raise ValueError(f"Strategy hash mismatch for {run['id']}")
    identity = {
        "id": run["strategy_id"],
        "version_id": run["strategy_version_id"],
        "content_hash": run["strategy_content_hash"],
    }
    if (
        result.strategy != identity
        or result.fund_code != run["fund_code"]
        or result.mode != run["mode"]
    ):
        raise ValueError(f"Result identity mismatch for {run['id']}")
    return document


def read_prices(
    db: sqlite3.Connection, run: sqlite3.Row, result: BacktestResult, root: Path
) -> dict[str, Any]:
    manifest = PriceManifest.model_validate(
        read_object(root, result.market_data_manifest["content_hash"])
    )
    if (manifest.tenant_id, manifest.user_id) != (run["tenant_id"], run["user_id"]):
        raise ValueError(f"Price manifest owner mismatch for {run['id']}")
    period = {"start": run["start_date"], "end": run["end_date"]}
    if manifest.period != period or result.period != period:
        raise ValueError(f"Period mismatch for {run['id']}")
    symbols = db.execute(
        """SELECT DISTINCT subject_code FROM daily_report_nodes WHERE node_type='holding_uzi'
           AND report_set_id IN (SELECT value FROM json_each(?)) ORDER BY subject_code""",
        (json.dumps(result.report_set_ids),),
    ).fetchall()
    # The service emits instruments in sorted report-symbol order, including non-traded stocks.
    prices = {}
    for row, instrument in zip(symbols, result.instruments, strict=True):
        symbol = row["subject_code"]
        instrument_id = instrument["instrument_id"]
        observation = manifest.observations[instrument_id]
        if (
            symbol.split(".")[0] != instrument["code"]
            or observation["instrument"] != instrument
        ):
            raise ValueError(f"Instrument mismatch for {symbol}")
        if observation["content_hash"] != result.market_data_hashes[instrument_id]:
            raise ValueError(f"Price hash mismatch for {symbol}")
        prices[symbol] = {"instrument": instrument, "bars": observation["bars"]}
    return prices


def read_signals(
    db: sqlite3.Connection, run: sqlite3.Row, result: BacktestResult
) -> list[dict[str, Any]]:
    plans = result.report_execution_plans
    rows = db.execute(
        """SELECT id, kind, subject_code, state, as_of_date, revision, effective_from,
                  expires_after, source_report_set_id, execution_plan_json, content_hash
           FROM trade_signals WHERE tenant_id=? AND user_id=? AND assignment_id=?
           AND strategy_version_id=? AND kind='holding_stock'
           AND id IN (SELECT value FROM json_each(?)) ORDER BY effective_from, revision""",
        (
            run["tenant_id"],
            run["user_id"],
            result.assignment_id,
            run["strategy_version_id"],
            json.dumps(list(plans)),
        ),
    ).fetchall()
    if len(rows) != len(plans):
        raise ValueError(f"Missing frozen signals for {run['id']}")
    signals = []
    for row in rows:
        plan = plans[row["id"]]
        stored_plan = ExecutionPlan.model_validate_json(row["execution_plan_json"])
        if json_content_hash(stored_plan.model_dump()) != json_content_hash(
            plan.model_dump()
        ):
            raise ValueError(f"Execution plan mismatch for {row['id']}")
        if (plan.subject_code, plan.source_report_set_id) != (
            row["subject_code"],
            row["source_report_set_id"],
        ):
            raise ValueError(f"Signal lineage mismatch for {row['id']}")
        signal = dict(row)
        del signal["execution_plan_json"]
        signal["execution_plan"] = plan.model_dump()
        signals.append(signal)
    return signals


def verify_inputs(
    db: sqlite3.Connection,
    run: sqlite3.Row,
    result: BacktestResult,
    signals: list[dict[str, Any]],
) -> None:
    # A/B assignments can recompute signals from the same owner's fund reports.
    reports = db.execute(
        """SELECT id, source_hash, revision FROM daily_report_sets
           WHERE id IN (SELECT value FROM json_each(?)) AND tenant_id=? AND user_id=? AND fund_code=?""",
        (
            json.dumps(result.report_set_ids),
            run["tenant_id"],
            run["user_id"],
            run["fund_code"],
        ),
    )
    by_id = {row["id"]: tuple(row) for row in reports}
    columns = BacktestColumns.parse_legacy_v0(run)
    request = columns.request
    if (
        request["initial_cash"] != run["initial_cash"]
        or request["assignment_id"] != result.assignment_id
    ):
        raise ValueError(f"Run parameters mismatch for {run['id']}")
    snapshot = {
        "request": {
            key: value
            for key, value in request.items()
            if key != "market_data_manifest_hash"
        },
        "strategy_content_hash": run["strategy_content_hash"],
        "reports": [by_id[report_id] for report_id in result.report_set_ids],
        "signals": [(signal["id"], signal["content_hash"]) for signal in signals],
        "market_data_hashes": result.market_data_hashes,
    }
    if json_content_hash(snapshot) != run["input_snapshot_hash"]:
        raise ValueError(f"Input snapshot mismatch for {run['id']}")
    if json_content_hash(columns.metrics) != json_content_hash(result.metrics):
        raise ValueError(f"Metrics mismatch for {run['id']}")


def export_backtest(backup: Path, objects: Path, prefix: str, output: Path) -> None:
    database, root, target = map(offline_path, (backup, objects, output))
    uri = f"{database.as_uri()}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        run = select_run(db, prefix)
        result = BacktestResult.model_validate(
            read_object(root, run["result_content_hash"])
        )
        document = read_strategy(db, run, result)
        prices = read_prices(db, run, result, root)
        signals = read_signals(db, run, result)
        verify_inputs(db, run, result, signals)
    fixture = {
        "schema_version": "1",
        "run_id": run["id"],
        "result_hash": run["result_content_hash"],
        "input_hash": run["input_snapshot_hash"],
        "strategy": result.strategy,
        "assignment_id": result.assignment_id,
        "fund_code": result.fund_code,
        "report_set_ids": result.report_set_ids,
        "period": result.period,
        "initial_cash": run["initial_cash"],
        "document": document,
        "prices": prices,
        "signals": signals,
        "expected": {"trades": result.trades, "metrics": result.metrics},
    }
    payload = canonical_json_bytes(fixture)
    with target.open("xb") as stream:
        stream.write(payload)
    target.chmod(0o400)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("objects", type=Path)
    parser.add_argument("run_prefix")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    export_backtest(args.backup, args.objects, args.run_prefix, args.output)


if __name__ == "__main__":
    main()
