"""Manifest precedence and access timing at the report service boundary."""

from datetime import date
from unittest.mock import Mock, patch

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.contracts.report_jobs import ManifestReference, ReportJobRequest
from research_system.strategies.contracts import StrategyDocumentV2
from research_system.strategies.models import StrategyAssignment, StrategyVersion
from research_system.strategies.orchestration import ReportOrchestrationService
from research_system.strategies.reports.batch_runner import FundInput, ReportDay
from research_system.strategies.service import OwnerScope


def manifest(
    service: object, batch: str | None, revision: bool
) -> dict[str, object] | None:
    as_of = date(2026, 8, 3)
    request = ReportJobRequest(assignment_id="assignment", dates=[as_of.isoformat()])
    if revision:
        request.input_revisions[as_of.isoformat()] = ManifestReference(
            manifest_id="revised", manifest_hash="h"
        )
    day = ReportDay(
        "job",
        request,
        as_of,
        OwnerScope("org", "u", "actor"),
        StrategyAssignment(id="assignment", fund_code="020464"),
        StrategyVersion(),
        StrategyDocumentV2(),
        "pin",
        "uzi",
        None,
        None,
        batch,
    )
    fund = FundInput(
        {"holdings": [{"symbol": "600000"}]}, {}, None, None, "bundle", True
    )
    reports = object.__new__(ReportOrchestrationService)
    with patch.object(reports, "holding_report_service", service, create=True):
        return reports._report_manifest(day, fund, ["600000"])


@pytest.mark.parametrize(
    ("batch", "revision", "selected"),
    [
        ("previous", True, "revised"),
        (None, True, "revised"),
        ("previous", False, "old"),
        (None, False, "new"),
    ],
)
def test_explicit_revision_precedes_retry_and_initial_freeze(
    batch: str | None, revision: bool, selected: str
) -> None:
    service = object.__new__(FundHoldingReportService)
    with (
        patch.object(
            service, "load_revised_report_inputs", return_value={"key": "revised"}
        ) as revised,
        patch.object(
            service, "frozen_report_manifest", return_value={"key": "old"}
        ) as frozen,
        patch.object(
            service, "freeze_report_inputs", return_value={"key": "new"}
        ) as freeze,
    ):
        assert manifest(service, batch, revision) == {"key": selected}
        assert [revised.call_count, frozen.call_count, freeze.call_count] == [
            int(selected == key) for key in ("revised", "old", "new")
        ]
        if selected == "old":
            frozen.assert_called_once_with("previous", tenant_id="org", user_id="u")
        if selected == "new":
            assert freeze.call_args.kwargs["context"]["fund_bundle_id"] == "bundle"


def test_injected_service_can_install_a_freeze_hook_after_initialization() -> None:
    calls: list[str] = []

    class Provider:
        def __init__(self) -> None:
            self.freeze: Mock | None = None

        @property
        def frozen_report_manifest(self) -> Mock:
            calls.append("read old")
            return Mock(side_effect=self.load)

        def load(self, batch: str, **scope: str) -> None:
            calls.append(batch)
            self.freeze = Mock(return_value={"key": "new"})

        @property
        def freeze_report_inputs(self) -> Mock | None:
            calls.append("read freeze")
            return self.freeze

    service = Provider()
    assert manifest(service, "previous", False) is None
    assert calls == ["read old", "previous", "read freeze"]
    assert service.freeze is not None
    service.freeze.assert_not_called()
    assert manifest(service, None, False) == {"key": "new"}
    service.freeze.assert_called_once()
