"""Freeze two V2 strategies' recorded signals for the same 20 final report sets."""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Json

from research_system.strategies.backtesting.result_store import (
    canonical_json_bytes,
    json_content_hash,
)
from research_system.strategies.contracts import (
    StrategyDocumentV2,
    strategy_content_hash,
)
from tests.replay.frozen import ExecutionPlan, open_snapshot, write_fixture

REPORT_COUNT = 20


@dataclass(frozen=True)
class StrategyRef:
    assignment_id: str
    version_id: str


class HoldingColumns(BaseModel):
    schema_version: Literal["0"]
    source_json: Json[dict[str, Any]]
    data_gaps_json: Json[list[str]]

    @classmethod
    def parse_legacy_v0(cls, row: sqlite3.Row) -> HoldingColumns:
        return cls(
            schema_version="0",
            source_json=row["source_json"],
            data_gaps_json=row["data_gaps_json"],
        )


def read_version(db: sqlite3.Connection, ref: StrategyRef) -> sqlite3.Row:
    row = db.execute(
        """SELECT a.tenant_id, a.user_id, a.fund_code, v.document_json, v.content_hash
           FROM strategy_assignments AS a JOIN strategy_versions AS v ON v.strategy_id=a.strategy_id
           WHERE a.id=? AND v.id=?""",
        (ref.assignment_id, ref.version_id),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"Version {ref.version_id} does not match assignment {ref.assignment_id}"
        )
    document = StrategyDocumentV2.model_validate_json(row["document_json"])
    if strategy_content_hash(document) != row["content_hash"]:
        raise ValueError(f"Document hash mismatch for {ref.version_id}")
    return row


def read_report(
    db: sqlite3.Connection, report_id: str, owner: tuple[str, str, str]
) -> dict[str, Any]:
    report = db.execute(
        """SELECT id, as_of_date, effective_date, revision, status, source_hash, data_gaps_json
           FROM daily_report_sets WHERE id=? AND tenant_id=? AND user_id=? AND fund_code=?
           AND status IN ('final','final_partial')""",
        (report_id, *owner),
    ).fetchone()
    if report is None:
        raise ValueError(f"Missing final fund report {report_id}")
    rows = db.execute(
        """SELECT id, subject_code, status, artifact_id, content_hash, confidence, disclosed_weight_pct,
                  data_gaps_json, source_json
           FROM daily_report_nodes WHERE report_set_id=? AND tenant_id=? AND user_id=?
           AND node_type='holding_uzi' ORDER BY rank""",
        (report_id, owner[0], owner[1]),
    )
    nodes = []
    for row in rows:
        columns = HoldingColumns.parse_legacy_v0(row)
        nodes.append(
            {
                **row,
                "source_json": columns.source_json,
                "data_gaps_json": columns.data_gaps_json,
            }
        )
    if not nodes:
        raise ValueError(f"No holding reports for {report_id}")
    return {
        **report,
        "data_gaps_json": json.loads(report["data_gaps_json"]),
        "nodes": nodes,
    }


def read_expected(
    db: sqlite3.Connection,
    ref: StrategyRef,
    report: dict[str, Any],
    owner: tuple[str, str, str],
) -> dict[str, Any]:
    rows = db.execute(
        """SELECT subject_code, state, execution_plan_json FROM trade_signals
           WHERE tenant_id=? AND user_id=? AND assignment_id=? AND strategy_version_id=?
           AND source_report_set_id=? AND revision=? AND as_of_date=? AND kind='holding_stock'""",
        (
            owner[0],
            owner[1],
            ref.assignment_id,
            ref.version_id,
            report["id"],
            report["revision"],
            report["as_of_date"],
        ),
    )
    expected = {}
    for row in rows:
        symbol = row["subject_code"]
        plan = ExecutionPlan.model_validate_json(row["execution_plan_json"])
        if plan.subject_code != symbol or plan.source_report_set_id != report["id"]:
            raise ValueError(
                f"Execution plan lineage mismatch for {report['id']} {symbol}"
            )
        expected[symbol] = {
            "state": row["state"],
            "execution_plan_hash": json_content_hash(plan.model_dump()),
        }
    if expected.keys() != {node["subject_code"] for node in report["nodes"]}:
        raise ValueError(
            f"Signal coverage mismatch for {ref.version_id} on {report['id']}"
        )
    return expected


def export_signals(
    backup: Path,
    strategy_a: StrategyRef,
    strategy_b: StrategyRef,
    report_ids: list[str],
    output: Path,
) -> None:
    if len(report_ids) != REPORT_COUNT or len(set(report_ids)) != REPORT_COUNT:
        raise ValueError(f"Select exactly {REPORT_COUNT} distinct report sets")
    if strategy_a.version_id == strategy_b.version_id:
        raise ValueError("A and B require distinct strategy versions")
    with closing(open_snapshot(backup)) as db:
        refs = {"A": strategy_a, "B": strategy_b}
        versions = {label: read_version(db, ref) for label, ref in refs.items()}
        scopes = {
            (row["tenant_id"], row["user_id"], row["fund_code"])
            for row in versions.values()
        }
        if len(scopes) != 1:
            raise ValueError("Assignments do not share an owner and fund")
        owner = scopes.pop()
        reports = [read_report(db, report_id, owner) for report_id in report_ids]
        strategies = {
            label: {
                "version_id": ref.version_id,
                "assignment_id": ref.assignment_id,
                "content_hash": versions[label]["content_hash"],
                "document": json.loads(versions[label]["document_json"]),
                "expected": {
                    report["id"]: read_expected(db, ref, report, owner)
                    for report in reports
                },
            }
            for label, ref in refs.items()
        }
    fixture = {
        "schema_version": "1",
        "fund_code": owner[2],
        "reports": reports,
        "strategies": strategies,
    }
    # Keep the source JSON intact because factor extraction reads the original nested layout.
    write_fixture(output, gzip.compress(canonical_json_bytes(fixture), mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("strategy_a", nargs=2, metavar="A_ASSIGNMENT_AND_VERSION")
    parser.add_argument("strategy_b", nargs=2, metavar="B_ASSIGNMENT_AND_VERSION")
    parser.add_argument("output", type=Path)
    parser.add_argument("report_ids", nargs="+")
    args = parser.parse_args()
    export_signals(
        args.backup,
        StrategyRef(*args.strategy_a),
        StrategyRef(*args.strategy_b),
        args.report_ids,
        args.output,
    )


if __name__ == "__main__":
    main()
