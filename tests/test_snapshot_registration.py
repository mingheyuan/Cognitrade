"""The default collector identity also selects post-fetch and archival work."""

from inspect import signature

from domain_packs.finance_ashare.tools.snapshot_collector import collect_snapshots
from research_system.api.finance_market_data_service import FinanceMarketDataService
from research_system.market_data import collection
from research_system.runtime import SnapshotCollector, finance
from research_system.runtime.diagnostics.status.uzi_provider_smoke import (
    run_uzi_provider_smoke,
)


def test_registered_collector_keeps_the_live_dispatch_identity() -> None:
    assert finance.collect_snapshots is collect_snapshots
    assert collection.collect_snapshots is collect_snapshots
    for entry in (
        collection.MarketDataCollectionCoordinator,
        FinanceMarketDataService,
        run_uzi_provider_smoke,
    ):
        assert signature(entry).parameters["collector"].default is collect_snapshots


def test_collection_uses_the_registered_keyword_contract() -> None:
    declared = signature(SnapshotCollector.__call__).parameters
    actual = signature(collect_snapshots).parameters
    assert list(declared)[1:] == list(actual)
    for name, parameter in actual.items():
        expected = declared[name]
        assert expected.kind == parameter.kind
        assert (expected.default is expected.empty) == (parameter.default is parameter.empty)
