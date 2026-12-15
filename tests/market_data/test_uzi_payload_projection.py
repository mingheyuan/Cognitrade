"""Native values, execution receipts and aliases at the snapshot boundary."""

from copy import deepcopy
from datetime import date

import pytest

from research_system.market_data.contracts import (
    CONTRACT_VERSION,
    LEGACY_UZI_CONTRACT_VERSIONS,
    SnapshotIngestInput,
)
from research_system.market_data.dimension_contracts import (
    registry_for_contract_version,
)
from research_system.market_data.uzi_adapter import UziSnapshotAdapter


def _adapt(
    version: str,
    dimension: str,
    facts: dict[str, object],
) -> SnapshotIngestInput:
    registry = registry_for_contract_version(version)
    snapshot = {
        "retrieved_at": "2026-08-20T10:00:00+08:00",
        "quality_status": "full",
        "snapshot_type": registry.get(dimension).snapshot_type,
        "facts": facts,
    }
    original = deepcopy(snapshot)
    result = UziSnapshotAdapter(registry=registry).adapt(
        snapshot,
        symbol="600519.SH",
        market="cn_equity",
        exchange_timezone="Asia/Shanghai",
        as_of_date=date(2026, 8, 20),
    )
    assert snapshot == original
    return result


def test_unequal_financial_series_omit_unreported_years_and_retain_explicit_null() -> (
    None
):
    data = {
        "financial_years": [2023, 2024, "2025"],
        "revenue_history": [0, 1],
        "net_profit_history": [None],
        "roe_history": [1, 2, 3, 4],
    }
    row = _adapt(CONTRACT_VERSION, "1_financials", {"_uzi_raw_result": {"data": data}})
    assert row.payload["periods"] == [
        {"period": "2023", "revenue": 0, "net_profit": None, "roe": 1},
        {"period": "2024", "revenue": 1, "roe": 2},
        {"period": "2025", "roe": 3},
    ]
    assert row.payload["latest"] == data


def test_capital_flow_preserves_missing_institutions_and_explicit_event_identity() -> (
    None
):
    data = {
        "institutional_history": {
            "quarters": ["Q1", "Q2"],
            "fund": [1],
            "qfii": [0, 2],
        },
        "hsgt": {"flow_history": [], "history": [1, 2]},
        "block_trades_recent": [None, {"price": 2}],
        "unlock": [{"event_type": "disclosure", "count": 4}],
        "unlock_schedule": [{"count": 5}],
    }
    row = _adapt(CONTRACT_VERSION, "12_capital_flow", data)
    assert row.payload["northbound"] == [1, 2]
    assert row.payload["institutions"] == [
        {"period": "Q1", "fund": 1, "qfii": 0, "social_security": None},
        {"period": "Q2", "fund": None, "qfii": 2, "social_security": None},
    ]
    assert row.payload["events"] == [
        {"event_type": "block_trade", "price": 2},
        {"event_type": "disclosure", "count": 4},
        {"event_type": "unlock_schedule", "count": 5},
    ]


@pytest.mark.parametrize(
    "version", [*sorted(LEGACY_UZI_CONTRACT_VERSIONS), CONTRACT_VERSION]
)
def test_unadjusted_history_and_execution_budget_keep_separate_provenance(
    version: str,
) -> None:
    data = {"ohlcv": [{"close": 11}], "indicators": {"ma": 5}}
    facts: dict[str, object] = {
        "_uzi_raw_result": {
            "data": data,
            "_unadjusted_ohlcv": [{"close": 22}],
            "source": "first",
        },
        "_unadjusted_ohlcv": [{"close": 33}],
        "_uzi_execution": {
            "lane": "worker",
            "input_contract": "v1",
            "search_budget": {"count": 0},
            "temporary": True,
        },
        "history": {"bars": [{"close": 44}]},
    }
    row = _adapt(version, "2_kline", facts)
    assert row.payload["ohlcv"] == [{"close": 22}]
    assert row.payload["indicators"] == {"ma": 5}
    assert row.payload["_uzi_raw_result"] == {"data": data, "source": "first"}
    assert row.payload["_uzi_execution"] == {
        "lane": "worker",
        "input_contract": "v1",
        "search_budget": {"count": 0},
    }
    assert row.query_manifest["coverage"]["ohlcv_adjustment"] == "unadjusted"


@pytest.mark.parametrize(
    "version", [*sorted(LEGACY_UZI_CONTRACT_VERSIONS), CONTRACT_VERSION]
)
def test_unadjusted_rows_preserve_native_versus_frozen_audit(version: str) -> None:
    row = _adapt(version, "2_kline", {"ohlcv": [{"close": 11}]})
    errors = row.validation["semantic_errors"]
    if version == CONTRACT_VERSION:
        assert (
            row.query_manifest["native_field_contract"]["field_contract_basis"]
            == "native_uzi"
        )
        assert not any("260 trading days" in message for message in errors)
    else:
        assert "unadjusted OHLCV has fewer than 260 trading days" in errors
