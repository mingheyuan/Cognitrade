"""Freeze service preflight and execution inputs, without production accounts or paths."""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from research_system.strategies.backtesting.result_store import canonical_json_bytes
from tests.replay.export_backtest import (
    BacktestColumns,
    export_backtest,
    read_object,
    select_run,
)
from tests.replay.frozen import ExecutionPlan, open_snapshot, write_fixture


def read_candidates(
    db: sqlite3.Connection, run: sqlite3.Row, assignment_id: str
) -> list[dict[str, Any]]:
    # Strict preflight needs final-session reports even if the plan takes effect
    # after the last trade. Preserve insertion order for equal-date revisions.
    rows = db.execute(
        """SELECT s.id, s.subject_code, s.kind, s.as_of_date, s.revision, s.state,
                  s.execution_plan_json, s.score_lower_bound, s.score_upper_bound,
                  s.confidence, s.coverage, s.source_report_set_id, s.effective_from,
                  s.expires_after, s.content_hash
           FROM trade_signals s JOIN daily_report_sets r ON r.id=s.source_report_set_id
           WHERE s.assignment_id=? AND s.strategy_version_id=? AND s.tenant_id=?
             AND s.user_id=? AND s.kind='holding_stock' AND s.as_of_date<=?
             AND s.expires_after>=? AND r.status IN ('final','final_partial')
             AND s.created_at <= (SELECT completed_at FROM backtest_runs WHERE id=?)
           ORDER BY s.rowid""",
        (
            assignment_id,
            run["strategy_version_id"],
            run["tenant_id"],
            run["user_id"],
            run["end_date"],
            run["start_date"],
            run["id"],
        ),
    )
    return [
        {
            **row,
            "execution_plan_json": ExecutionPlan.model_validate_json(
                row["execution_plan_json"]
            ).model_dump(),
        }
        for row in rows
    ]


def read_service_inputs(
    db: sqlite3.Connection, run: sqlite3.Row, ledger: dict[str, Any]
) -> dict[str, Any]:
    assignment_id = ledger["assignment_id"]
    (assignment,) = db.execute(
        """SELECT a.fund_name, a.effective_from, a.mode, v.version_number
           FROM strategy_assignments a JOIN strategy_versions v ON v.strategy_id=a.strategy_id
           WHERE a.id=? AND v.id=? AND a.tenant_id=? AND a.user_id=?""",
        (assignment_id, run["strategy_version_id"], run["tenant_id"], run["user_id"]),
    )
    candidates = read_candidates(db, run, assignment_id)
    if not {row["id"] for row in ledger["signals"]} <= {
        row["id"] for row in candidates
    }:
        raise ValueError(f"Candidate set excludes a traded input for {run['id']}")
    report_ids = {row["source_report_set_id"] for row in candidates}
    reports = db.execute(
        """SELECT id, as_of_date, effective_date, pin_set_hash, revision, status,
                  max_top_n, source_hash
           FROM daily_report_sets WHERE id IN (SELECT value FROM json_each(?))
             AND tenant_id=? AND user_id=? AND fund_code=? ORDER BY rowid""",
        (
            json.dumps(sorted(report_ids)),
            run["tenant_id"],
            run["user_id"],
            run["fund_code"],
        ),
    ).fetchall()
    if len(reports) != len(report_ids):
        raise ValueError(f"Missing or unrelated report in {run['id']}")
    holdings = db.execute(
        """SELECT id, report_set_id, node_type, subject_code, subject_name, rank,
                  disclosed_weight_pct, effective_weight_pct, canonical_key, status
           FROM daily_report_nodes WHERE report_set_id IN (SELECT value FROM json_each(?))
             AND node_type='holding_uzi' ORDER BY rowid""",
        (json.dumps(ledger["report_set_ids"]),),
    )
    request = BacktestColumns.parse_legacy_v0(run).request
    return {
        "assignment": dict(assignment),
        "benchmark": request["benchmark"],
        "report_policy": request["report_policy"],
        "reports": [dict(row) for row in reports],
        "holdings": [dict(row) for row in holdings],
        "candidates": candidates,
    }


def export_service(backup: Path, objects: Path, prefix: str, output: Path) -> None:
    with TemporaryDirectory() as folder:
        path = Path(folder) / "ledger.json"
        export_backtest(backup, objects, prefix, path)
        ledger = json.loads(path.read_bytes())
    with closing(open_snapshot(backup)) as db:
        run = select_run(db, prefix)
        inputs = read_service_inputs(db, run, ledger)
    result = read_object(objects.resolve(), ledger["result_hash"])
    market = read_object(
        objects.resolve(), result["market_data_manifest"]["content_hash"]
    )
    # Rebind only the storage owner in the test. No object URI or identity is required.
    del market["tenant_id"], market["user_id"]
    del ledger["prices"], ledger["signals"]
    fixture = {**ledger, **inputs, "market": market}
    write_fixture(output, gzip.compress(canonical_json_bytes(fixture), mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("objects", type=Path)
    parser.add_argument("run_prefix")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    export_service(args.backup, args.objects, args.run_prefix, args.output)


if __name__ == "__main__":
    main()
