"""Frozen query proof and native availability keep separate admission rules."""

from datetime import date

import pytest

from research_system.market_data.contracts import (
    CONTRACT_VERSION,
    LEGACY_UZI_CONTRACT_VERSIONS,
    SnapshotIngestInput,
    SnapshotStatus,
)
from research_system.market_data.dimension_contracts import (
    registry_for_contract_version,
)
from research_system.market_data.uzi_adapter import UziSnapshotAdapter


def _historical(
    version: str,
    dimension: str,
    raw: dict[str, object],
    attempts: list[dict[str, object]],
) -> SnapshotIngestInput:
    registry = registry_for_contract_version(version)
    snapshot = {
        "snapshot_type": registry.get(dimension).snapshot_type,
        "quality_status": "full",
        "retrieved_at": "2026-08-20T10:00+08:00",
        "facts": {"_uzi_raw_result": {"data": raw}, **raw},
        "source": {"provider_id": "fixture"},
        "source_trace": attempts,
        "historical_reconstruction": {
            "safe": True,
            "requested_as_of_date": "2026-08-19",
            "strategy": "published_archive",
        },
    }
    return UziSnapshotAdapter(registry=registry).adapt(
        snapshot,
        symbol="600519.SH",
        market="cn_equity",
        exchange_timezone="Asia/Shanghai",
        as_of_date=date(2026, 8, 19),
    )


@pytest.mark.parametrize("version", sorted(LEGACY_UZI_CONTRACT_VERSIONS))
@pytest.mark.parametrize(
    ("scope", "executed", "bounded", "empty"),
    [
        ("industry", True, True, False),
        ("futures_prices", False, True, False),
        ("futures_prices", True, False, False),
        ("futures_prices", True, True, True),
    ],
)
def test_verified_zero_prices_require_an_executed_bounded_contract_query(
    version: str,
    scope: str,
    executed: bool,
    bounded: bool,
    empty: bool,
) -> None:
    row = _historical(
        version,
        "9_futures",
        {},
        [
            {
                "query_scope": scope,
                "status": "no_data",
                "bounded_query_completed": bounded,
                "request_executed": executed,
                "in_window_count": 0,
            }
        ],
    )
    manifest = row.query_manifest
    assert row.status == (
        SnapshotStatus.VERIFIED_EMPTY if empty else SnapshotStatus.DATA_GAP
    )
    assert manifest["required_sources"] == (
        ["fixture"] if scope == "futures_prices" else []
    )
    if empty:
        assert manifest["native_empty_observation"]["query_status"] == {
            "status": "success",
            "result_count": 0,
        }
    else:
        assert (
            manifest["degradation"]["reason_code"] == "historical_price_query_unproven"
        )


@pytest.mark.parametrize(
    "version", [*sorted(LEGACY_UZI_CONTRACT_VERSIONS), CONTRACT_VERSION]
)
def test_kline_does_not_prove_other_price_fields(version: str) -> None:
    row = _historical(
        version,
        "2_kline",
        {
            "ohlcv": [],
            "corporate_actions": [],
            "adjustment_factors": [],
            "field_queries": {"corporate_actions": {"status": "timeout"}},
        },
        [{"status": "success"}],
    )
    queries = row.query_manifest["field_queries"]
    assert list(queries) == ["ohlcv", "corporate_actions"]
    assert queries["corporate_actions"] == {
        "status": "timeout",
        "query_scope": "field",
        "field": "corporate_actions",
    }
    assert queries["ohlcv"]["sources"] == [
        {"status": "success", "source": "fixture", "result_count": 0}
    ]


@pytest.mark.parametrize(
    "version", [*sorted(LEGACY_UZI_CONTRACT_VERSIONS), CONTRACT_VERSION]
)
def test_scalar_observations_contribute_to_total_and_retain_their_source_count(
    version: str,
) -> None:
    row = _historical(
        version,
        "0_basic",
        {"market_cap": 100, "price": 30},
        [{"status": "success", "count": 2}],
    )
    assert row.query_manifest["result_count"] == 2
    queries = row.query_manifest["field_queries"]
    for key in ("price", "market_cap"):
        assert queries[key]["result_count"] == 0
        assert queries[key]["sources"][0]["result_count"] == 2


@pytest.mark.parametrize(
    "version", [*sorted(LEGACY_UZI_CONTRACT_VERSIONS), CONTRACT_VERSION]
)
def test_retryable_diagnostics_keep_provider_and_error_type(version: str) -> None:
    attempts: list[dict[str, object]] = [
        {"status": "skipped", "provider_id": "first", "request_executed": False},
        {"status": "timeout", "error_type": "ReadTimeout", "source_id": "fallback"},
    ]
    row = _historical(version, "7_industry", {}, attempts)
    assert row.query_manifest["source_trace"] == attempts
    assert row.query_manifest["required_sources"] == ["fallback"]
    assert row.query_manifest["provider_failure"] == {
        "reason_code": "historical_provider_failure",
        "retryable": True,
        "message": "fallback: timeout (ReadTimeout)",
    }
