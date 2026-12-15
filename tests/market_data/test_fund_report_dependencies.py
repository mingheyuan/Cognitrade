from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest

from research_system.market_data.fund_report_dependencies import (
    freeze_manifest_dependencies,
    resolve_fund_bundle,
    validate_fund_report_manifest,
)
from research_system.market_data.models import MarketDataBundle
from research_system.market_data.reference_validation import validate_bundle_reference
from research_system.market_data.report_inputs import ReportInputError
from research_system.market_data.repository import MarketDataRepository


def fund_manifest() -> dict[str, Any]:
    symbols = [f"{i:06}" for i in range(1, 11)]
    return {
        "report_kind": "fund_top_holdings",
        "items": [{"symbol": symbol + ".SZ", "weight": 1.0} for symbol in symbols],
        "dependencies": [
            {
                "market": "CN_FUND",
                "symbol": "020464",
                "dependency_kind": "fund_top_holdings",
                "context": {
                    "fund_code": "020464",
                    "selected_top_n": "10",
                    "holding_symbols": symbols,
                    "holding_weights": dict.fromkeys(symbols, 1.0),
                },
            }
        ],
    }


def test_holding_order_and_weight_tolerance() -> None:
    manifest = fund_manifest()
    manifest["items"][1]["weight"] += 1e-9
    validate_fund_report_manifest(manifest, fund_code="020464")
    manifest["items"][1]["weight"] += 1e-6
    with pytest.raises(ReportInputError) as weight:
        validate_fund_report_manifest(manifest, fund_code="020464")
    assert weight.value.code == "fund_holding_weight_mismatch"
    manifest["items"].reverse()
    with pytest.raises(ReportInputError) as order:
        validate_fund_report_manifest(manifest, fund_code="020464")
    assert order.value.code == "fund_holding_portfolio_mismatch"


@pytest.mark.parametrize("field", ["holding_weights", "selected_top_n"])
def test_missing_parent_commitment(field: str) -> None:
    manifest = fund_manifest()
    del manifest["dependencies"][0]["context"][field]
    with pytest.raises(ReportInputError) as error:
        validate_fund_report_manifest(manifest, fund_code="020464")
    assert error.value.code == "fund_report_dependency_integrity_mismatch"


def test_absent_optional_dependency_does_not_query_repository() -> None:
    repository = Mock(spec=MarketDataRepository)
    assert (
        freeze_manifest_dependencies(
            repository=repository,
            requested=[],
            stock_items=[],
            as_of_date=date(2026, 11, 3),
            requested_evaluation_at=None,
            current_time=datetime(2026, 11, 3, 16, tzinfo=UTC),
        )
        == []
    )
    assert not repository.method_calls


def test_evaluation_cannot_precede_parent_cutoff() -> None:
    cutoff = datetime(2026, 11, 3, 16, tzinfo=UTC)
    repository = Mock(spec=MarketDataRepository)
    bundle = MarketDataBundle(
        status="published", cutoff_at=cutoff, as_of_date=cutoff.date(), manifest_hash="a" * 64
    )
    repository.get_bundle.return_value = bundle
    raw = {"bundle_id": "b1", "bundle_manifest_hash": "a" * 64}
    assert resolve_fund_bundle(repository, raw, cutoff.date(), cutoff, cutoff) == (bundle, cutoff)
    with pytest.raises(ReportInputError) as error:
        resolve_fund_bundle(repository, raw, cutoff.date(), cutoff - timedelta(seconds=1), cutoff)
    assert error.value.code == "fund_holding_after_report_evaluation"


def test_invalidated_reference_never_loads_snapshots() -> None:
    repository = Mock(spec=MarketDataRepository)
    bundle = MarketDataBundle(status="published", invalidated_at=datetime(2026, 11, 3, 16, tzinfo=UTC))
    with pytest.raises(ReportInputError) as error:
        validate_bundle_reference(repository, bundle)
    assert error.value.code == "bundle_reference_invalid"
    assert not repository.method_calls
