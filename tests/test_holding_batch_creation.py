"""Fund batch admission, canonical reuse and durable submission order."""

from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import ReportInputError
from research_system.runtime import Settings


def _service(root: Path) -> FundHoldingReportService:
    return FundHoldingReportService(
        settings=Settings.model_construct(runs_root=root),
        agent_os=Mock(),
        run_service=Mock(report_input_service=None),
    )


def _input() -> dict[str, object]:
    return {
        "frozen": {
            "source_artifact_id": "source",
            "fund_code": "020464",
            "fund_name": "demo",
            "top_n": 10,
            "fund_bundle_id": "fb",
            "holding_source": "disclosure",
            "data_gap": [],
            "stale_level": "current",
            "holdings": [
                {"symbol": "600001", "supported": True},
                {"symbol": "600002", "supported": True},
                {"symbol": "600003", "supported": True},
                {"symbol": "0700.HK", "supported": False},
            ],
        }
    }


def test_multiple_conflicting_parents_stop_before_read(tmp_path: Path) -> None:
    with (
        closing(_service(tmp_path)) as service,
        patch.object(service, "resolve_fund_input") as resolve,
    ):
        dependencies = [
            {"dependency_kind": "fund_top_holdings", "bundle_id": b}
            for b in ("fb", "other")
        ]
        with pytest.raises(ReportInputError) as exc:
            service.create_batch(
                fund_code="020464",
                profile="lite",
                report_manifest={"dependencies": dependencies},
            )
        assert exc.value.code == "fund_bundle_manifest_mismatch"
        resolve.assert_not_called()


def test_force_reuses_a_running_batch(tmp_path: Path) -> None:
    existing = {"status": "running", "batch_id": "b"}
    with (
        closing(_service(tmp_path)) as service,
        patch.object(service, "resolve_fund_input", return_value=_input()),
        patch.object(service, "_find_existing", return_value=existing),
        patch.object(service, "_write_batch") as save,
        patch.object(service, "_submit_item") as submit,
    ):
        assert (
            service.create_batch(fund_code="020464", profile="lite", force=True)
            is existing
        )
        save.assert_not_called()
        submit.assert_not_called()


def test_selected_children_are_submitted_after_state_is_written(tmp_path: Path) -> None:
    events = Mock()
    with (
        closing(_service(tmp_path)) as service,
        patch.object(service, "resolve_fund_input", return_value=_input()),
        patch.object(service, "_prepare_child", return_value="new") as prepare,
        patch.object(service, "_write_batch", events.save),
        patch.object(service, "_submit_item", events.submit),
        patch.object(service, "_public", side_effect=lambda state: state),
    ):
        result = service.create_batch(
            fund_code="020464",
            profile=" Medium ",
            as_of_date="2026-07-06",
            canonical_reuse={"600001": {"run_id": "cached", "confidence": 0.0}},
            selected_symbols=iter([" 600003 "]),
        )
        assert [call[0] for call in events.mock_calls] == ["save", "submit"]
        events.submit.assert_called_once_with(result["batch_id"], "600003", "new")
        prepare.assert_called_once()
        assert result["profile"] == "medium"
        cached, excluded, queued, unsupported = result["holdings"]
        assert cached["canonical_reused"] and cached["confidence"] == 0.0
        assert cached["attempt_run_ids"] == ["cached"]
        assert excluded["failure_reason_code"] == "not_selected_for_retry"
        assert queued["status"] == "queued"
        assert unsupported["status"] == "unsupported"
        assert result["counts"]["deliverable"] == 1
        assert result["data_gap"] == ["unsupported_holding_market"]


def test_failed_write_cannot_enqueue_children(tmp_path: Path) -> None:
    with (
        closing(_service(tmp_path)) as service,
        patch.object(service, "resolve_fund_input", return_value=_input()),
        patch.object(service, "_prepare_child", side_effect=["a", "b", "c"]),
        patch.object(service, "_write_batch", side_effect=OSError("batch unavailable")),
        patch.object(service, "_submit_item") as submit,
    ):
        with pytest.raises(OSError, match="batch unavailable"):
            service.create_batch(fund_code="020464", profile="lite")
        submit.assert_not_called()
