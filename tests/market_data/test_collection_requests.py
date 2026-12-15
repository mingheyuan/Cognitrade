"""Per-day selection must preserve the requested scope and injected transport."""

from datetime import UTC, date, datetime
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from research_system.configuration.settings import Settings
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.collection_requests import (
    CollectionClaim,
    CollectionPhase,
    CollectionWork,
)
from research_system.market_data.collection_tasks import CollectionSpec
from research_system.persistence.database import StrategyDatabase


def macro_request(symbol: str) -> CollectionSpec:
    return CollectionSpec(
        id=symbol, job_id="job", symbol=symbol, market="CN_EQUITY", exchange_timezone="Asia/Shanghai",
        dimension="3_macro", start_date=date(2025, 3, 10), end_date=date(2025, 3, 10),
    )


def test_scoped_macro_requests_keep_dependency_first_and_stock_order() -> None:
    fetch = Mock(return_value=[])
    coordinator = MarketDataCollectionCoordinator(Mock(), collector=fetch)
    day = date(2025, 3, 10)
    specs = [macro_request("600519.SH"), macro_request("002371.SZ")]
    claim = CollectionClaim(specs, "force_all", "manual", datetime(2025, 3, 10, 10, tzinfo=UTC))
    work = CollectionWork(coordinator, "job", "worker", claim, Event())
    try:
        with (
            patch.object(coordinator, "_local_today", return_value=day),
            patch.object(coordinator.store, "job_concurrency", return_value=2),
            patch.object(coordinator, "_record_provider_progress") as progress,
        ):
            assert work.fetch_sources() == CollectionPhase.PERSISTING
        assert fetch.call_count == 1
        request = fetch.call_args.kwargs
        assert request["symbols"] == ["600519.SH", "002371.SZ"]
        assert request["snapshot_types"] == ["market", "macro"]
        assert request["max_workers"] == 2
        assert request["uzi_root_route"] is False and request["no_resume"] is False
        assert request["as_of_date"] is None and request["cutoff_at"] is None
        assert [entry.kwargs["phase"] for entry in progress.call_args_list] == ["starting", "persisting"]
        assert progress.call_args_list[1].kwargs["completed"] == 2
    finally:
        coordinator.close()


def test_historical_macro_preparation_does_not_bypass_injected_collector(tmp_path: Path) -> None:
    fetch = Mock()
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    settings = Settings(
        provider_policy_path=tmp_path / "policy", data_sources_path=tmp_path / "sources",
        mcp_servers_path=tmp_path / "servers", workspace_root=tmp_path, runs_root=tmp_path / "runs",
        reports_root=tmp_path / "reports", memory_root=tmp_path / "memory", config_root=tmp_path / "config",
        domain_packs_root=tmp_path / "domains",
    )
    coordinator = MarketDataCollectionCoordinator(database, collector=fetch, settings=settings)
    spec = macro_request("600519.SH")
    claim = CollectionClaim([spec], "force_all", "manual", datetime(2025, 3, 10, 10, tzinfo=UTC))
    work = CollectionWork(coordinator, "job", "worker", claim, Event())
    try:
        with (
            patch.object(coordinator, "_local_today", return_value=date(2025, 3, 11)),
            patch.object(coordinator.store, "job_concurrency", return_value=1),
            patch.dict("os.environ", {
                "UZI_RESEARCH_ARCHIVE_PER_SYMBOL_SECONDS": "360",
                "UZI_RESEARCH_ARCHIVE_MAX_SECONDS": "3600",
            }),
            patch("research_system.market_data.collection_requests.monotonic", return_value=7),
            patch("research_system.market_data.preferred_archive_sources.acquire_preferred_archive_source") as live,
            patch("research_system.market_data.macro_derivation.monotonic", return_value=7),
        ):
            assert work.fetch_sources() == CollectionPhase.PERSISTING
        live.assert_not_called()
        fetch.assert_not_called()
        packet = work.snapshots["600519", "macro", spec["start_date"]]["_pit_native_derivation"]
        assert packet["deadline_at"] == work.deadline == 607
        assert packet["_cancellation"] is work.cancellation
        assert packet["reason_code"] == "macro_basic_dependency_missing"
    finally:
        coordinator.close()
        database.close()
