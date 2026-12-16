"""Durable ordering and visibility of persisted holding batches."""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.fund_holding_report_service import (
    FundHoldingBatchNotFound,
    FundHoldingReportService,
)
from research_system.runtime import write_json


@pytest.fixture
def service(tmp_path: Path) -> Iterator[FundHoldingReportService]:
    agent = Mock()
    agent.run_store.load_run_paths.return_value.root = tmp_path
    settings = Mock(spec=["runs_root"], runs_root=tmp_path)
    reports = FundHoldingReportService(
        settings=settings, agent_os=agent, run_service=Mock(spec=[])
    )
    try:
        write_json(
            tmp_path / "request.json", {"user_id": "reader", "tenant_id": "team"}
        )
        reports._write_batch(
            {
                "batch_id": "b",
                "request_id": "r",
                "status": "running",
                "profile": "full",
                "fund_bundle_id": "bundle",
                "fund_name": "组合",
                "source_data_gap": ["private"],
                "holdings": [{"symbol": "600000", "status": "queued"}],
                "_report_data_manifest": {"id": "frozen"},
                "counts": {"deliverable": 0, "supported": 1},
            },
            event_type="started",
        )
        yield reports
    finally:
        reports.close()


@pytest.mark.parametrize(("user", "tenant"), [("reader", "other"), ("other", "team")])
def test_cached_snapshot_cannot_bypass_scope(
    service: FundHoldingReportService, user: str, tenant: str
) -> None:
    first = service._load_batch("b", user_id="reader", tenant_id="team")
    first["holdings"][0]["status"] = "failed"
    with pytest.raises(FundHoldingBatchNotFound):
        service._load_batch("b", user_id=user, tenant_id=tenant)
    assert (
        service._load_batch("b", user_id="reader", tenant_id="team")["holdings"][0][
            "status"
        ]
        == "queued"
    )


def test_terminal_event_failure_does_not_publish_terminal_snapshot(
    service: FundHoldingReportService, tmp_path: Path
) -> None:
    batch = service._load_batch("b")
    batch["status"] = "failed"
    destination = tmp_path / "execution_events.jsonl"
    destination.rename(tmp_path / "earlier.jsonl")
    destination.mkdir()
    with pytest.raises(IsADirectoryError):
        service._write_batch(batch, event_type="failed")
    assert service._load_batch("b")["status"] == "running"


def test_terminal_event_and_public_artifact_keep_lineage(
    service: FundHoldingReportService, tmp_path: Path
) -> None:
    batch = service._load_batch("b")
    batch["status"] = "cancelled"
    service._write_batch(batch, event_type="stopped")
    events = [
        json.loads(line)
        for line in (tmp_path / "execution_events.jsonl").read_text().splitlines()
    ]
    assert [e["event_type"] for e in events] == [
        "started",
        "stopped",
        "assistant_message_ready",
    ]
    assert events[-1]["delivery_status"] == "cancelled"
    assert events[-1]["event_id"] != events[-2]["event_id"]
    old, current = [
        json.loads(line)
        for line in (tmp_path / "artifact_board.jsonl").read_text().splitlines()
    ]
    assert current["supersedes_artifact_id"] == old["artifact_id"]
    assert current["user_id"] == "reader"
    assert current["tenant_id"] == "team"
    assert current["content"]["status"] == "cancelled"
    assert "source_data_gap" not in current["content"]
    assert not any(k.startswith("_report_data_manifest") for k in current["content"])
    assert service._manifest_for_state(batch) == {"id": "frozen"}
