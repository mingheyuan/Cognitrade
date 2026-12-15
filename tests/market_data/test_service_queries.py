"""Read published market data through the original service on a query-only database."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import text

from research_system.configuration import Settings
from research_system.market_data.bundles import BundlePublisher
from research_system.market_data.instruments import SecurityIdentityResolver
from research_system.market_data.service import (
    MarketDataCenterService,
    MarketDataServiceError,
)
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW, ingest_complete_set


@pytest.fixture
def center(tmp_path: Path) -> Iterator[tuple[MarketDataCenterService, str]]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    with db.session() as session:
        repo, _ = ingest_complete_set(session)
        bundle_id = (
            BundlePublisher(repo)
            .publish(symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW)
            .id
        )
    with db.session() as session:
        session.execute(text("PRAGMA query_only=ON"))
    service = MarketDataCenterService(
        db, Settings.from_env(tmp_path), identity_resolver=SecurityIdentityResolver()
    )
    try:
        yield service, bundle_id
    finally:
        service.close()
        db.close()


def test_snapshot_details_do_not_leak_into_lists(
    center: tuple[MarketDataCenterService, str],
) -> None:
    service, _ = center
    page = service.list_snapshots(
        symbol=" 600519.sh ",
        dimension_id="0_basic",
        as_of_date=AS_OF,
        limit=500,
        offset=-1,
    )
    assert (page["limit"], page["offset"], page["total_count"]) == (200, 0, 1)
    summary = page["items"][0]
    assert "payload" not in summary and "evidence" not in summary
    detail = service.get_snapshot(summary["snapshot_id"])
    assert detail["content_hash"] == summary["content_hash"]
    assert detail["source_provider"] == detail["evidence"][0]["provider"]
    assert detail["payload"]["fixture_dimension"] == "0_basic"


def test_workspace_and_bundle_views_read_the_same_frozen_manifest(
    center: tuple[MarketDataCenterService, str],
) -> None:
    service, bundle_id = center
    page = service.list_bundles(symbol="600519.sh", as_of_date=AS_OF)
    assert page["total_count"] == 1 and "items" not in page["items"][0]
    detail = service.get_bundle(bundle_id)
    assert detail["integrity_verified"] is True
    assert detail["materialized_snapshot_count"] == len(detail["items"]) == 22
    view = service.get_workspace_market_data(
        symbol="600519.SH", market="a", as_of_date=AS_OF
    )
    assert (
        view["bundle_manifest_hash"]
        == detail["manifest_hash"]
        == page["items"][0]["manifest_hash"]
    )
    assert view["data_source_mode"] == "bundle_only"
    sections = view["sections"]
    assert list(sections) == [
        "market",
        "kline",
        "fundamental",
        "capital_flow",
        "sentiment",
        "events",
        "lhb",
        "dimensions",
    ]
    assert (
        sections["market"]
        == sections["dimensions"]["0_basic"]
        == view["snapshots"][0]["facts"]
    )
    assert sections["market"] is not sections["dimensions"]["0_basic"]
    assert sections["kline"] is not view["snapshots"][2]["facts"]


def test_absent_data_never_starts_collection(
    center: tuple[MarketDataCenterService, str],
) -> None:
    service, _ = center
    assert service.list_bundles(symbol="000001.SZ")["total_count"] == 0
    with pytest.raises(MarketDataServiceError) as error:
        service.get_workspace_market_data(symbol="000001.SZ", as_of_date=AS_OF)
    assert (error.value.code, error.value.status_code) == (
        "published_bundle_missing",
        404,
    )
    assert service.get_contract(market="CN_FUND")["asset_family"] == "fund"
    assert service.get_contract(market="CN_EQUITY")["asset_family"] == "equity"
