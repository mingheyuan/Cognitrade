from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.market_data.report_gateways import (
    ConfiguredDatabase,
    ManifestGateway,
    ManifestReader,
    ScopedManifestReader,
)
from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    ReportInputError,
    ReportInputGateway,
    ReportInputService,
)
from research_system.strategies.database import StrategyDatabase
from tests.market_data.test_report_manifest_validation import make_manifest
from tests.replay.export_native import ReferenceDatabase


def test_complete_gateway_includes_parent_and_scoped_reads() -> None:
    database = StrategyDatabase("sqlite://")
    try:
        gateway: ManifestGateway = DatabaseReportInputGateway(database)
        assert isinstance(database, ConfiguredDatabase)
        assert isinstance(gateway, ManifestReader)
        assert isinstance(gateway, ScopedManifestReader)
        assert ReportInputService(gateway).has_fund_report_lineage
    finally:
        database.close()


def test_immutable_export_database_has_no_connection_url(tmp_path: Path) -> None:
    database = ReferenceDatabase(tmp_path / "backup")
    assert not isinstance(database, ConfiguredDatabase)
    assert isinstance(DatabaseReportInputGateway(database), ManifestReader)


def test_equity_gateway_preserves_stock_only_freeze() -> None:
    gateway = Mock(spec=ReportInputGateway)
    gateway.freeze_report_manifest.return_value = make_manifest()
    service = ReportInputService(gateway)
    assert not service.has_fund_report_lineage
    manifest = service.freeze_fund_holdings(
        fund_code="020464",
        expected_symbols=["600519"],
        as_of_date="2026-08-20",
        tenant_id="tenant",
        user_id="owner",
    )
    assert manifest["manifest_id"] == "m1"
    assert gateway.freeze_report_manifest.call_args.kwargs["symbols"] == ["600519"]


def test_equity_gateway_rejects_revisions_and_fund_parent_requests() -> None:
    service = ReportInputService(Mock(spec=ReportInputGateway))
    with pytest.raises(ReportInputError) as revision:
        service.revise_manifest(
            manifest_id="m", manifest_hash="2" * 64, symbols=["600519"], tenant_id="tenant", user_id="owner"
        )
    assert revision.value.code == "report_input_revision_unsupported"
    with pytest.raises(ReportInputError) as parent:
        service.resolve_fund_report_parent(fund_code="020464", as_of_date="2026-08-20")
    assert parent.value.code == "fund_bundle_gateway_unavailable"
