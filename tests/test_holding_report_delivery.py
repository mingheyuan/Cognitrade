"""Historical duration parsing and repeatable public batch projections."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import ReportInputError
from research_system.runtime import Settings


@pytest.mark.parametrize(
    ("start", "finish", "duration"),
    [
        ("2026-09-01Z", "2026-09-01T00:00:30", 30.0),
        ("2026-09-01Z13:00:00", "2026-09-01T14:00:00", 0.0),
        ("2026-09-01T12:00:00Z", "2026-09-01T12:00:00.001844+00:00", 0.002),
        ("2026-09-01T12:00:00Z", "2026-09-01T11:00:00Z", 0.0),
    ],
)
def test_duration_retains_the_stored_timestamp_convention(
    start: str, finish: str, duration: float
) -> None:
    assert (
        FundHoldingReportService._duration_seconds(
            {"created_at": start, "updated_at": finish}
        )
        == duration
    )


def test_mixed_offsets_are_not_given_an_implicit_zone() -> None:
    with pytest.raises(TypeError):
        FundHoldingReportService._duration_seconds(
            {
                "created_at": "2026-09-01T11:00:00",
                "completed_at": "2026-09-01T12:00:00Z",
            }
        )


def test_rejected_parent_is_projected_only_on_supported_holdings(
    tmp_path: Path,
) -> None:
    agent = Mock()
    agent.run_store.load_run_paths.return_value.root = tmp_path
    runs = Mock()
    inputs = runs.report_input_service
    inputs.has_fund_report_lineage = True
    inputs.validate_fund_report_manifest_reference.side_effect = ReportInputError(
        "revoked", "expired"
    )
    service = FundHoldingReportService(
        settings=Settings.model_construct(runs_root=tmp_path),
        agent_os=agent,
        run_service=runs,
    )
    try:
        (tmp_path / "request.json").write_text('{"user_id":"owner"}', encoding="utf-8")
        service._write_batch(
            {
                "batch_id": "b",
                "request_id": "req",
                "profile": "medium",
                "status": "completed",
                "fund_code": "020464",
                "fund_name": "组合",
                "fund_bundle_id": "bundle",
                "counts": {"deliverable": 1, "supported": 1, "unsupported": 1},
                "holdings": [
                    {
                        "symbol": "600000",
                        "status": "completed",
                        "supported": True,
                        "report_available": True,
                    },
                    {"symbol": "NVDA", "status": "unsupported", "supported": False},
                ],
                "report_manifest_id": "manifest",
                "report_manifest_hash": "digest",
                "_report_data_manifest": {"id": "frozen"},
            },
            event_type="snapshot",
        )
        durable = (
            tmp_path / "fund_holding_batch.json",
            tmp_path / "artifact_board.jsonl",
        )
        before = [p.read_bytes() for p in durable]
        projected = service.detail("b", user_id="owner")
        assert projected["status"] == "failed"
        assert projected["counts"]["deliverable"] == 0
        assert projected["counts"]["failed"] == 1
        assert projected["holdings"][0]["failure_reason_code"] == "revoked"
        assert projected["holdings"][1]["status"] == "unsupported"
        (row,) = service.artifacts("b", user_id="owner")["artifacts"]
        assert row["content"]["holdings"] == projected["holdings"]
        assert row["risk_flags"] == ["fund_report_parent_dependency_invalidated"]
        assert [p.read_bytes() for p in durable] == before
    finally:
        service.close()
