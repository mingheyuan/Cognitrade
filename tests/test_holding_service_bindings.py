"""Lazy report input binding for database and embedded providers."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import DatabaseReportInputGateway, ReportInputService


def test_late_binding_sees_the_current_fund_gateway() -> None:
    runs = object.__new__(AgentOSRunService)
    reports = object.__new__(FundHoldingReportService)
    reports.run_service = runs
    gateway = DatabaseReportInputGateway(Mock())
    inputs = ReportInputService(gateway)
    with patch.object(runs, "_report_inputs", None, create=True):
        assert reports.report_input_service is None
        assert (
            reports.resolve_fund_input(fund_code="020464", as_of_date="2026-08-04")
            is None
        )
        with patch.object(runs, "_report_inputs", inputs):
            assert reports.report_input_service is inputs
            assert reports._has_fund_report_lineage()
            with patch.object(
                gateway, "resolve_fund_report_parent", side_effect=ValueError("expired")
            ) as resolve:
                with pytest.raises(ValueError, match="expired"):
                    reports.resolve_fund_input(
                        fund_code="020464",
                        as_of_date="2026-08-04",
                        fund_bundle_id="pinned",
                    )
                assert resolve.call_args.kwargs["fund_bundle_id"] == "pinned"
        assert reports.report_input_service is None


@pytest.mark.parametrize("validate_by_reference", [True, False])
def test_validation_path_tracks_the_capabilities_of_the_gateway(
    validate_by_reference: bool, tmp_path: Path
) -> None:
    reports = object.__new__(FundHoldingReportService)
    gateway = DatabaseReportInputGateway(Mock())
    inputs = ReportInputService(gateway)
    reports.run_service = Mock(report_input_service=inputs)
    reports.agent_os = Mock()
    reports.agent_os.run_store.load_run_paths.return_value = SimpleNamespace(
        root=tmp_path
    )
    state = {
        "status": "completed",
        "batch_id": "one",
        "fund_code": "020464",
        "holdings": [{"symbol": "600000", "supported": True}],
        "_report_data_manifest": {"id": "m"},
        "report_manifest_id": "m",
        "report_manifest_hash": "h",
    }
    with (
        patch(
            "research_system.api.fund_holding_report_service.read_json",
            return_value={"user_id": "u", "tenant_id": "t"},
        ),
        patch.object(
            inputs, "gateway", gateway if validate_by_reference else SimpleNamespace()
        ),
        patch.object(inputs, "validate_fund_report_manifest_reference") as validate,
        patch.object(inputs, "load_fund_report_manifest") as load,
        patch.object(
            reports, "_manifest_for_state", return_value={"id": "m"}
        ) as read_manifest,
    ):
        result = reports._public_delivery_state(state)
        assert result["status"] == "completed"
        if validate_by_reference:
            validate.assert_called_once_with(
                {"manifest_id": "m", "manifest_hash": "h"},
                fund_code="020464",
                expected_symbols=["600000"],
                user_id="u",
                tenant_id="t",
            )
            read_manifest.assert_not_called()
            load.assert_not_called()
        else:
            validate.assert_not_called()
            read_manifest.assert_called_once_with(state)
            load.assert_called_once_with(
                {"id": "m"},
                fund_code="020464",
                expected_symbols=["600000"],
                user_id="u",
                tenant_id="t",
            )
