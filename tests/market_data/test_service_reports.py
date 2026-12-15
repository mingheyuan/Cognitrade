"""Market report preflight preserves parent scope, source links and holding order."""

from datetime import date

import pytest

from research_system.market_data.bundles import BundlePublisher
from research_system.market_data.fund_holdings_contracts import (
    FUND_TOP_HOLDINGS_REGISTRY,
)
from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.service_inputs import MarketDataServiceError
from research_system.market_data.service_reports import ReportManifestInput
from research_system.persistence.database import StrategyDatabase
from tests.market_data.test_fund_proof_validation import historical_snapshot

REGISTRY = FUND_TOP_HOLDINGS_REGISTRY


def test_parent_bundle_supplies_the_holdings_and_pins() -> None:
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    ingest = historical_snapshot()
    with database.session() as session:
        repository = MarketDataRepository(session)
        snapshot = SnapshotIngestionService(repository, registry=REGISTRY).ingest(
            ingest
        )
        bundle = BundlePublisher(repository, registry=REGISTRY).publish(
            symbol=ingest.symbol,
            market=ingest.market,
            as_of_date=ingest.as_of_date,
            now=ingest.observed_at,
        )
    request = {
        "asset_family": "fund",
        "report_kind": "fund_top_holdings",
        "symbols": [" 020464.of "],
        "fund_bundle_id": bundle.id,
        "as_of_date": ingest.as_of_date,
        "weights": {"020464": 1.0},
    }
    report = ReportManifestInput.from_request(request, "owner", database, REGISTRY)
    assert report.symbols == [item["symbol"] for item in ingest.payload["holdings"]]
    assert report.context["weights"] == {
        symbol: 10.0 - index for index, symbol in enumerate(report.symbols)
    }
    assert report.context["markets"] == dict.fromkeys(report.symbols, "CN_EQUITY")
    assert report.context["bundle_dependencies"] == [
        {
            "dependency_kind": "fund_top_holdings",
            "bundle_id": bundle.id,
            "bundle_manifest_hash": bundle.manifest_hash,
            "snapshot_id": snapshot.id,
            "snapshot_content_hash": snapshot.content_hash,
        }
    ]
    with pytest.raises(MarketDataServiceError) as error:
        ReportManifestInput.from_request(
            dict(request, as_of_date="2026-08-02"), "owner", database, REGISTRY
        )
    assert error.value.code == "fund_holding_bundle_scope_mismatch"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        (
            {"asset_family": "fund", "report_kind": "single_stock"},
            "fund_report_kind_mismatch",
        ),
        ({"asset_family": "bond"}, "report_asset_family_invalid"),
        ({"asset_family": "equity"}, "fund_report_dependency_required"),
        (
            {"asset_family": "fund", "as_of_date": "2026-08-01"},
            "fund_report_single_parent_required",
        ),
        (
            {"asset_family": "fund", "as_of_date": "2026-08-01", "symbols": ["020464"]},
            "fund_holding_bundle_required",
        ),
    ],
)
def test_scope_validation_precedes_storage(
    overrides: dict[str, object], code: str
) -> None:
    with pytest.raises(MarketDataServiceError) as error:
        ReportManifestInput.from_request(
            {"report_kind": "fund_top_holdings", **overrides},
            "owner",
            StrategyDatabase("sqlite://"),
            REGISTRY,
        )
    assert error.value.code == code


def test_stock_request_keeps_evaluation_time_and_workflow_pins() -> None:
    report = ReportManifestInput.from_request(
        {
            "symbols": [" 600519.sh "],
            "as_of_date": "2026-08-01",
            "evaluation_at": "2026-08-01T09:00:00+08:00",
            "workflow_pins": {"version": "v2"},
        },
        "owner",
        StrategyDatabase("sqlite://"),
        REGISTRY,
    )
    assert report.symbols == ["600519.SH"]
    assert report.as_of_date == date(2026, 8, 1)
    assert report.context["requested_evaluation_at"] == "2026-08-01T01:00:00+00:00"
    assert report.workflow_pins == {"version": "v2"}
