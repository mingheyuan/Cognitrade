"""Worker ownership and preflight decisions before an individual report starts."""

from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import ReportInputError
from research_system.runtime import Settings, write_json


@pytest.mark.parametrize("reason", ["revoked", "blocked", "cancelled"])
def test_child_admission_failure_never_enters_the_agent(
    tmp_path: Path, reason: str
) -> None:
    agent = Mock()
    service = FundHoldingReportService(
        settings=Settings.model_construct(runs_root=tmp_path),
        agent_os=agent,
        run_service=Mock(report_input_service=None),
    )
    item: dict[str, object] = {
        "symbol": "s",
        "child_run_id": "child",
        "status": "queued",
        "supported": True,
    }
    batch = {
        "batch_id": "b",
        "holdings": [item],
        "cancel_requested": reason == "cancelled",
    }
    with (
        closing(service),
        patch.object(service, "_load_batch", return_value=batch),
        patch.object(service, "_write_batch") as save,
        patch.object(service, "_holding_input_preflight") as check,
    ):
        if reason == "revoked":
            check.side_effect = ReportInputError("revoked", "expired")
        else:
            check.return_value = {
                "can_start_analysis": False,
                "input_blockers": [
                    {"dim": "d2", "reason_code": "bad"},
                    {"dimension": "d1"},
                    {"dim": "d2"},
                ],
            }
        service._execute_item("b", "s", "child")
        agent.inspect_run.assert_not_called()
        agent.handle_request.assert_not_called()
        save.assert_called_once()
        if reason == "cancelled":
            check.assert_not_called()
            assert item["status"] == "cancelled"
            assert save.call_args.kwargs["event_type"] == "fund_holding_child_cancelled"
        elif reason == "revoked":
            assert item["data_gap"] == ["revoked"]
            assert (
                save.call_args.kwargs["event_type"]
                == "fund_holding_input_integrity_failed"
            )
        else:
            assert item["failure_reason_code"] == "bad"
            assert item["data_gap"] == ["input_preflight_blocked", "d1", "d2"]
            assert (
                save.call_args.kwargs["event_type"]
                == "fund_holding_input_preflight_blocked"
            )


def test_terminal_update_does_not_overwrite_replacement_child(tmp_path: Path) -> None:
    agent = Mock()
    agent.run_store.load_run_paths.return_value.root = tmp_path
    agent.inspect_run.return_value = {
        "mode": "graph",
        "snapshot": {"status": "completed"},
    }
    write_json(tmp_path / "request.json", {"user_query": "offline"})
    service = FundHoldingReportService(
        settings=Settings.model_construct(runs_root=tmp_path),
        agent_os=agent,
        run_service=Mock(report_input_service=None),
    )
    old = {
        "holdings": [
            {
                "symbol": "s",
                "child_run_id": "old",
                "status": "queued",
                "supported": True,
            }
        ]
    }
    current = {
        "holdings": [
            {
                "symbol": "s",
                "child_run_id": "new",
                "status": "queued",
                "supported": True,
            }
        ]
    }
    with (
        closing(service),
        patch.object(service, "_load_batch", side_effect=[old, current]),
        patch.object(service, "_write_batch") as save,
        patch.object(service, "_report_state", return_value=(True, [])),
    ):
        service._execute_item("b", "s", "old")
        save.assert_called_once()
        assert save.call_args.kwargs["event_type"] == "fund_holding_child_started"
        assert current["holdings"][0] == {
            "symbol": "s",
            "child_run_id": "new",
            "status": "queued",
            "supported": True,
        }
