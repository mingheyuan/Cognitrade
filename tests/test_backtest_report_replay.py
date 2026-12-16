from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.report_replay import (
    FrozenReportPrices,
    ReplayManifest,
    validate_report_price_basis,
)
from research_system.strategies.backtesting.result_store import (
    ContentAddressedResultStore,
)
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import StrategyAssignment

START = date(2026, 8, 3)
END = date(2026, 8, 4)


def test_manifest_reuses_observations_and_index_failure_without_fetching(tmp_path: Path) -> None:
    stock = InstrumentResolver.resolve_stock("688012")
    failure: dict[str, object] = {
        "status": "unavailable",
        "reason": "market_history_missing_in_data_center",
    }
    manifest: ReplayManifest = {
        "observations": {
            stock.instrument_id: {
                "instrument": stock.payload(),
                "bars": [{"date": START.isoformat(), "open": None, "close": 4.2}],
                "content_hash": "f" * 64,
                "source": {
                    "price_unit": "per_share",
                    "adjustment": "raw",
                    "currency": "CNY",
                    "evidence_mode": "fixture",
                },
            }
        },
        "benchmark_failures": {"hs300": failure},
    }
    loader = Mock(side_effect=AssertionError("unexpected price request"))
    prices = FrozenReportPrices(START, END, START, manifest, loader, lambda: None, {})
    bars = prices.bars_for(stock)
    assert bars[0]["open"] is None
    assert prices.market_hashes == {stock.instrument_id: "f" * 64}
    assert prices.benchmarks({"initial_disclosed_weights_static": False}, [], {}) == {"hs300": failure}
    loader.assert_not_called()
    store = ContentAddressedResultStore(tmp_path)
    saved = prices.store_manifest(store, StrategyAssignment(tenant_id="t", user_id="u"))
    data = store.get_json(saved.uri)
    assert data["benchmark_failures"] == {"hs300": failure}
    assert data["observations"][stock.instrument_id]["bars"] == bars


def test_incomplete_manifest_blocks_provider_fallback() -> None:
    loader = Mock(side_effect=AssertionError("unexpected price request"))
    prices = FrozenReportPrices(START, END, START, {"observations": {}}, loader, lambda: None, {})
    with pytest.raises(StrategyConflict) as failure:
        prices.bars_for(InstrumentResolver.resolve_stock("688012"))
    assert failure.value.code == "market_manifest_symbol_missing"
    assert prices.market_hashes == {}
    loader.assert_not_called()


def test_action_coverage_must_start_by_reference_day() -> None:
    with pytest.raises(StrategyConflict) as failure:
        validate_report_price_basis(
            {
                "adjustment": "raw",
                "currency": "CNY",
                "price_unit": "per_share",
                "snapshot_id": "observation",
                "corporate_action_coverage": {
                    "start": "2026-08-04",
                    "end": "2026-08-05",
                    "verified": True,
                },
            },
            START,
            END,
        )
    assert failure.value.code == "report_price_action_coverage_unverified"
    assert failure.value.details["required_price_basis_range"] == {
        "start": "2026-08-03",
        "end": "2026-08-04",
    }
