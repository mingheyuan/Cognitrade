from unittest.mock import Mock

import pytest

from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    ReportInputError,
    ReportInputGateway,
    ReportInputService,
    slots_for_manifest,
)
from research_system.schemas.protocol import RequestEnvelope
from tests.market_data.test_report_manifest_validation import make_manifest


def report_request() -> RequestEnvelope:
    return RequestEnvelope(
        user_query="600519",
        intent="stock_check",
        tenant_id="tenant",
        user_id="owner",
        slots={"symbols": ["600519"]},
        constraints={"research_profile": "deep", "analysis_as_of_date": "2026-08-20"},
    )


def test_intake_defers_record_creation_until_profile_is_known() -> None:
    gateway = Mock(spec=ReportInputGateway)
    request = report_request()
    del request.constraints["research_profile"]
    assert ReportInputService(gateway).freeze_request(request) is request
    assert not gateway.method_calls


def test_fresh_request_freezes_once_and_leaves_original_unchanged() -> None:
    gateway = Mock(spec=ReportInputGateway)
    gateway.freeze_report_manifest.return_value = make_manifest()
    request = report_request()
    original = request.model_dump()
    result = ReportInputService(gateway).freeze_request(request)
    assert request.model_dump() == original
    assert result.constraints["report_manifest_hash"] == "2" * 64
    assert result.constraints["data_source_mode"] == "bundle_only"
    gateway.freeze_report_manifest.assert_called_once()
    gateway.load_frozen_report_manifest.assert_not_called()


def test_partial_pin_rejected_before_gateway_access() -> None:
    gateway = Mock(spec=ReportInputGateway)
    request = report_request()
    request.constraints["report_manifest_id"] = "m1"
    with pytest.raises(ReportInputError) as error:
        ReportInputService(gateway).freeze_request(request)
    assert error.value.code == "report_manifest_pin_incomplete"
    assert not gateway.method_calls


def test_exact_reference_loads_owned_manifest_and_sets_stock_hash() -> None:
    gateway = Mock(spec=ReportInputGateway)
    request = report_request()
    request.constraints.update(report_manifest_id="m1", report_manifest_hash="2" * 64)
    manifest = make_manifest()
    gateway.load_frozen_report_manifest.return_value = manifest
    result = ReportInputService(gateway).freeze_request(request)
    gateway.load_frozen_report_manifest.assert_called_once_with(
        manifest_id="m1", manifest_hash="2" * 64, tenant_id="tenant", user_id="owner"
    )
    assert (
        result.constraints["market_data_bundle_manifest_hash"]
        == manifest["items"][0]["bundle"]["manifest_hash"]
    )
    gateway.freeze_report_manifest.assert_not_called()


def test_scoped_reload_uses_database_rows() -> None:
    gateway = Mock(spec=DatabaseReportInputGateway)
    gateway.load_frozen_report_manifest_items.return_value = make_manifest()
    request = report_request()
    request.constraints["data_source_mode"] = "bundle_only"
    request.slots.update(slots_for_manifest(make_manifest()))
    request.slots["snapshots"][0]["caller_only"] = True
    result = ReportInputService(gateway).freeze_request(request)
    gateway.load_frozen_report_manifest_items.assert_called_once_with(
        manifest_id="m1",
        manifest_hash="2" * 64,
        tenant_id="tenant",
        user_id="owner",
        symbols=["600519"],
    )
    assert "caller_only" not in result.slots["snapshots"][0]
    assert "caller_only" in request.slots["snapshots"][0]
    gateway.freeze_report_manifest.assert_not_called()
    gateway.load_frozen_report_manifest.assert_not_called()
