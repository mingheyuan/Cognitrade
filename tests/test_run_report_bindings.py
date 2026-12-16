"""Admission before recovery for native and injected run services."""

from pathlib import Path
from unittest.mock import Mock, patch

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import ReportInputService
from research_system.runtime import AgentOS, Settings
from research_system.schemas import RequestEnvelope


def test_batch_recovery_waits_for_both_native_preflights(tmp_path: Path) -> None:
    agent = object.__new__(AgentOS)
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    reports = object.__new__(FundHoldingReportService)
    inputs = ReportInputService(Mock())
    service = AgentOSRunService(agent)
    calls: list[str] = []

    def recover() -> None:
        assert agent._resolved_request_preflight == inputs.freeze_request
        assert agent._continuation_preflight == inputs.validate_continuation_request
        calls.append("batches")

    try:
        service.bind_fund_holding_reports(reports)
        service._deferred_report_recovery = True
        with (
            patch.object(
                service,
                "_recover_pending_runs",
                side_effect=lambda: calls.append("runs"),
            ),
            patch.object(reports, "recover_pending_batches", side_effect=recover),
        ):
            service.bind_report_inputs(inputs)
            service.bind_report_inputs(inputs)
        assert calls == ["runs", "batches", "batches"]
    finally:
        service.close()


def test_embedded_host_can_bind_reports_during_adoption(tmp_path: Path) -> None:
    agent = Mock(spec=["settings"])
    agent.settings = Mock(spec=["runs_root"], runs_root=tmp_path)
    reports = Mock()
    service = AgentOSRunService(agent)
    try:
        service._deferred_report_recovery = True
        with patch.object(
            service,
            "_recover_pending_runs",
            side_effect=lambda: service.bind_fund_holding_reports(reports),
        ):
            service.bind_report_inputs(Mock(spec=["freeze_request"]))
        reports.recover_pending_batches.assert_called_once_with()
    finally:
        service.close()


def test_valid_pinned_request_skips_freezing(tmp_path: Path) -> None:
    agent = object.__new__(AgentOS)
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    service = AgentOSRunService(agent)
    inputs = ReportInputService(Mock())
    request = RequestEnvelope(user_query="历史披露")
    try:
        service.bind_report_inputs(inputs)
        with (
            patch.object(
                inputs, "validate_pinned_manifest_reference", return_value=True
            ) as validate,
            patch.object(inputs, "freeze_request") as freeze,
        ):
            assert service._prepare_background_report_inputs(request) is request
            validate.assert_called_once_with(request)
            freeze.assert_not_called()
    finally:
        service.close()
