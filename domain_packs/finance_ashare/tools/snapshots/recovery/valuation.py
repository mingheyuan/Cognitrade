"""Recover valuation from the existing basic snapshot without issuing another query."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from ..quality import missing_dimension_value, positive_dimension_value
from . import (
    attach_recovery_receipt,
    build_recovery_receipt,
    find_future_dated_paths,
    merge_recovered_fields,
    reject_historical_recovery,
    replace_failed_result,
)


def valuation_has_core(data: Mapping[str, object]) -> bool:
    return any(
        positive_dimension_value(data.get(field))
        for field in ("pe", "pe_ttm", "pe_dynamic", "pb")
    )


def _parse_basic_dependency(
    dependencies: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[Mapping[str, Any], Mapping[str, Any] | None]:
    result = (dependencies or {}).get("0_basic") or {}
    data = result.get("data")
    return result, data if isinstance(data, dict) else None


def _project_basic_valuation(basic: Mapping[str, Any]) -> dict[str, object]:
    pe = basic.get("pe_ttm")
    basis = "ttm"
    if missing_dimension_value(pe):
        pe = basic.get("pe_dynamic")
        basis = "dynamic"
        if missing_dimension_value(pe):
            pe = None
    pb = basic.get("pb")
    return {
        "pe": str(pe) if pe is not None else None,
        "pb": str(pb) if not missing_dimension_value(pb) else None,
        "current_price": basic.get("price"),
        "market_cap_raw": basic.get("market_cap_raw"),
        "industry": basic.get("industry"),
        "pe_basis": basis if pe is not None else None,
    }


def _merge_valuation(
    snapshot: dict[str, object],
    projected: Mapping[str, object],
    source_id: str,
    as_of_date: date | None,
) -> dict[str, object]:
    dependency_source = {
        "skill": "uzi_dependency_recovery",
        "vendor": "Agent OS",
        "provider_id": "dependency.0_basic",
        "source_id": source_id,
        "chain_position": 1,
        "dim": "valuation",
        "from_cache": False,
    }
    recovery = {
        "source": dependency_source,
        "source_trace": [
            {
                "provider_id": "dependency.0_basic",
                "source_id": dependency_source["source_id"],
                "status": "available",
            }
        ],
    }
    merged = merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_valuation_unavailable_current_fields_recovered_from_0_basic",
        force_fields={"pe", "pb"},
    )
    if as_of_date is not None:
        accepted = {key: value for key, value in projected.items() if not missing_dimension_value(value)}
        swapped = replace_failed_result(
            merged,
            symbol=str(snapshot.get("symbol") or ""),
            recovered_data=accepted,
            recovery_source=dependency_source,
            recovery_provider_id="dependency.0_basic",
            extra_envelope={"_valuation_source_policy": "0_basic_dependency"},
            always_update_source=True,
        )
        receipt = build_recovery_receipt(
            status="passed",
            dimension="10_valuation",
            as_of_date=as_of_date,
            accepted_fields=list(accepted),
            provider_id="dependency.0_basic",
        )
        return attach_recovery_receipt(swapped, receipt)
    return merged


def recover_valuation_snapshot(
    *,
    snapshot: dict[str, object],
    dependencies: Mapping[str, Mapping[str, Any]] | None,
    as_of_date: date | None = None,
) -> dict[str, object]:
    basic_result, basic = _parse_basic_dependency(dependencies)
    if not basic:
        if as_of_date is None:
            return snapshot
        return reject_historical_recovery(
            snapshot, dimension="10_valuation", as_of_date=as_of_date,
            rejection_reason="dependency_0_basic_missing",
        )
    if as_of_date is not None and (
        basic_result.get("error")
        or basic_result.get("_timeout")
        or not positive_dimension_value(basic.get("price"))
        or find_future_dated_paths(basic_result, as_of_date)
    ):
        return reject_historical_recovery(
            snapshot, dimension="10_valuation", as_of_date=as_of_date,
            rejection_reason="dependency_0_basic_unverified_or_future_dated",
        )
    projected = _project_basic_valuation(basic)
    if all(missing_dimension_value(value) for value in projected.values()):
        if as_of_date is None:
            return snapshot
        return reject_historical_recovery(
            snapshot, dimension="10_valuation", as_of_date=as_of_date,
            rejection_reason="dependency_0_basic_no_valuation_fields",
        )
    if as_of_date is not None and projected["pe"] is None and projected["pb"] is None:
        return reject_historical_recovery(
            snapshot, dimension="10_valuation", as_of_date=as_of_date,
            rejection_reason="dependency_0_basic_missing_pe_and_pb",
        )
    return _merge_valuation(snapshot, projected, str(basic_result.get("source") or "0_basic"), as_of_date)
