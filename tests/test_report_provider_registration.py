"""The same domain exceptions must reach the adapters and HTTP translators."""

import pytest

from domain_packs.finance_ashare import holding_reports, reporting
from research_system.api import fund_holding_report_service
from research_system.api.routes import fund_holding_reports, runs
from research_system.market_data import fund_holdings_adapter
from research_system.runtime import finance
from research_system.strategies import orchestration


def test_holding_report_services_share_errors_and_freezer() -> None:
    assert finance.holdings is holding_reports
    assert orchestration.freeze_fund_holdings is holding_reports.freeze_fund_holdings
    assert fund_holdings_adapter.FundHoldingReportError is holding_reports.FundHoldingReportError
    frozen: dict[str, object] = {"stale_level": "confirmation_required"}
    assert (
        fund_holding_reports.StaleHoldingsConfirmationRequired
        is holding_reports.StaleHoldingsConfirmationRequired
    )
    with pytest.raises(holding_reports.StaleHoldingsConfirmationRequired) as caught:
        fund_holding_report_service.require_stale_confirmation(frozen, confirmed=False)
    assert caught.value.frozen is frozen


def test_report_routes_keep_renderers_and_exception_classes() -> None:
    assert finance.renderer is reporting
    assert runs.render_uzi_native_image is reporting.render_uzi_native_image
    assert runs.render_uzi_native_one_liner is reporting.render_uzi_native_one_liner
    assert runs.render_uzi_native_pdf is fund_holding_report_service.render_uzi_native_pdf
    with pytest.raises(runs.ReportArtifactMissingError):
        fund_holding_report_service.render_uzi_native_html([], run_id="offline")
