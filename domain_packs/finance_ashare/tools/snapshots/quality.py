"""Normalize provider values while preserving the priority of declared quality."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID

from research_system.common.numbers import parse_python_float

from . import UZI_FETCHER_BY_SNAPSHOT_TYPE

UNAVAILABLE_QUALITY_STATUSES = {
    "degraded",
    "data_gap",
    "assumption_only",
    "no_data",
    "provider_unavailable",
    "rate_limited",
    "parse_failed",
}


def normalize_json_value(value: Any) -> Any:
    """Convert provider-native scalar values into strict JSON values.

    AkShare and pandas may expose ``date``, ``Timestamp`` or NumPy scalar
    objects inside otherwise ordinary dictionaries.  Pack artifacts and the
    raw-provider cache are JSON contracts, so those runtime-specific values
    must be normalized at the Pack boundary instead of relying on permissive
    ``default=str`` persistence.
    """

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, Enum):
        return normalize_json_value(value.value)
    if isinstance(value, (Path, UUID)):
        return str(value)
    if isinstance(value, dict):
        return {
            str(normalize_json_value(key)): normalize_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [normalize_json_value(item) for item in value]

    return _normalize_provider_scalar(value)


def _normalize_provider_scalar(value: Any) -> Any:
    # NumPy scalar values expose ``item``; pandas Timestamp-like values expose
    # ``to_pydatetime``.  Keep these imports optional because providers are
    # allowed to run without pandas/NumPy in lightweight tests.
    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):
        converted = to_pydatetime()
        if converted is not value:
            return normalize_json_value(converted)
    scalar_item = getattr(value, "item", None)
    if callable(scalar_item):
        converted = scalar_item()
        if converted is not value:
            return normalize_json_value(converted)
    if str(value) in {"<NA>", "NaT", "nan"}:
        return None
    return value


def parse_snapshot_quality(snapshot: Mapping[str, object]) -> str:
    facts = snapshot.get("facts")
    declared = (
        str(
            snapshot.get("quality_status")
            or snapshot.get("status")
            or (facts.get("availability") if isinstance(facts, dict) else None)
            or ""
        )
        .strip()
        .lower()
    )
    if declared in UNAVAILABLE_QUALITY_STATUSES:
        return declared
    return "degraded" if snapshot.get("degraded") else "available"


def missing_dimension_value(value: object) -> bool:
    """Return whether a provider value carries no usable observation.

    Zero is deliberately not treated as missing here: a verified zero can be
    a valid percentage, balance or event count.  Callers that require a
    positive metric (for example price or PE) apply that rule separately.
    """

    if value is None:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        return normalized in {
            "",
            "-",
            "--",
            "—",
            "n/a",
            "na",
            "none",
            "null",
            "nan",
            "暂无",
            "暂无数据",
            "无数据",
        }
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return not value
    return False


_QUALITY_STATUS = {"full": "available", "partial": "degraded", "missing": "data_gap"}
_TRANSPORT_FAILURES = {
    "error", "failed", "provider_unavailable", "rate_limited", "parse_failed", "timeout",
}


def parse_raw_result(snapshot: Mapping[str, object]) -> dict[str, Any] | None:
    facts = snapshot.get("facts")
    result = facts.get("_uzi_raw_result") if isinstance(facts, dict) else None
    return dict(result) if isinstance(result, dict) else None


def _parse_governance(facts: dict[str, object]) -> dict[str, object]:
    from research_system.adapters.vendors.controller_pledge import (
        sanitize_governance_pledge,
    )

    # Company statistics cannot fill the controller's personal pledge field.
    facts = sanitize_governance_pledge(facts)
    envelope = facts.get("_uzi_raw_result")
    if isinstance(envelope, dict) and isinstance(envelope.get("data"), dict):
        data = sanitize_governance_pledge(envelope["data"])
        controller_fields = {"pledge", "pledges", "actual_controller", "controller", "controller_pledge_coverage"}
        if data.get("pledge"):
            for field in controller_fields:
                facts.pop(field, None)
        elif facts.get("pledge"):
            for field in controller_fields:
                data.pop(field, None)
        facts["_uzi_raw_result"] = {**envelope, "data": data}
    return facts


def parse_dimension_observations(snapshot: Mapping[str, object]) -> dict[str, object]:
    facts = snapshot.get("facts")
    return _merge_facts(facts if isinstance(facts, dict) else {})


def _merge_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    from research_system.market_data.native_field_contracts import native_empty_value

    raw = facts.get("_uzi_raw_result")
    data = raw.get("data") if isinstance(raw, dict) else None
    observations = dict(data) if isinstance(data, dict) else {}
    for field, value in facts.items():
        if field.startswith("_") or field in {"availability", "data_gap", "message"}:
            continue
        if field not in observations or native_empty_value(observations[field]):
            observations[field] = value
    return observations


def _parse_source_failure(
    raw: object, snapshot: Mapping[str, Any],
) -> tuple[bool, str | None, list[str]]:
    if not isinstance(raw, dict):
        previous_error = "uzi_pipeline_error" in (snapshot.get("degrade_reasons") or [])
        return previous_error, None, []
    metadata = raw.get("_pipeline")
    pipeline = metadata if isinstance(metadata, dict) else {}
    quality = pipeline.get("quality")
    error = raw.get("error") or (pipeline.get("error") if quality in {None, "", "error"} else None)
    message = str(error).strip() if error else None
    failed = bool(message or raw.get("_timeout") or quality == "error")
    return failed, message, list(pipeline.get("data_gaps") or []) if failed else []


def _parse_native_quality(
    snapshot: Mapping[str, Any], dimension: str
) -> dict[str, Any]:
    from research_system.market_data.native_field_contracts import native_field_quality

    facts = dict(snapshot.get("facts") or {})
    if dimension == "11_governance":
        facts = _parse_governance(facts)
    contract = native_field_quality(dimension, {"raw": _merge_facts(facts)})
    source_error, error, pipeline_gaps = _parse_source_failure(facts.get("_uzi_raw_result"), snapshot)
    declared = str(snapshot.get("quality_status") or snapshot.get("status") or "").lower()
    transport_failure = declared in _TRANSPORT_FAILURES
    historical_disclosure = (
        facts.get("availability") == "historically_unavailable"
        or facts.get("excluded_from_scoring") is True
    )
    if source_error or transport_failure or historical_disclosure:
        quality = declared if transport_failure else "data_gap"
        native_quality = "error" if source_error or transport_failure else contract["quality"]
        gaps = pipeline_gaps if source_error else list(contract["data_gaps"])
        reasons = list(snapshot.get("degrade_reasons") or [])
        if source_error:
            reasons = list(dict.fromkeys([*reasons, "uzi_pipeline_error"]))
        reason = error or snapshot.get("degrade_reason") or native_quality
    else:
        native_quality = contract["quality"]
        quality = _QUALITY_STATUS[native_quality]
        gaps = list(contract["data_gaps"])
        reasons = [] if native_quality == "full" else [f"uzi_pipeline_{native_quality}"]
        reason = reasons[0] if reasons else None
    if not historical_disclosure:
        facts["availability"] = quality
    return {
        **snapshot,
        "facts": facts,
        "quality_status": quality,
        "native_quality_status": native_quality,
        "native_field_contract": contract,
        "degraded": quality != "available",
        "missing_fields": gaps,
        "degrade_reason": reason,
        "degrade_reasons": reasons,
    }


def apply_dimension_quality_contract(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Only declared native fields populate the business gap list."""
    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(str(snapshot.get("snapshot_type") or ""))
    if dimension is None:
        return dict(snapshot)
    return _parse_native_quality(snapshot, dimension)


def parse_pipeline_quality(
    *,
    snapshot_type: str,
    symbol: str,
    data: Mapping[str, Any],
    pipeline_meta: Mapping[str, Any],
    error: str,
) -> tuple[str | None, list[str], list[str]]:
    """Project native field quality while retaining the native ERROR short circuit."""
    del symbol
    from research_system.market_data.native_field_contracts import native_field_quality

    if error or str(pipeline_meta.get("quality") or "").lower() == "error":
        return "data_gap", list(pipeline_meta.get("data_gaps") or []), ["uzi_pipeline_error"]
    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    if dimension is None:
        return None, [], []
    result = native_field_quality(dimension, {"raw": data})
    quality = result["quality"]
    return (
        _QUALITY_STATUS[quality],
        result["data_gaps"],
        [] if quality == "full" else [f"uzi_pipeline_{quality}"],
    )


def _parse_host_quality(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(snapshot)
    supplied = normalized.get("facts")
    facts = dict(supplied) if isinstance(supplied, dict) else {}
    normalized["facts"] = facts
    declared = parse_snapshot_quality(normalized)
    reasons = list(normalized.get("degrade_reasons") or [])
    if normalized.get("degrade_reason"):
        reasons.append(normalized["degrade_reason"])
    reasons.extend(facts.get("data_gap") or [])
    missing = list(normalized.get("missing_fields") or [])
    raw = facts.get("_uzi_raw_result")
    if isinstance(raw, dict):
        metadata = raw.get("_pipeline")
        pipeline = metadata if isinstance(metadata, dict) else {}
        error = str(raw.get("error") or pipeline.get("error") or "").strip()
        # A host-only dimension has no native registry, but can have a pipeline failure.
        if error or str(pipeline.get("quality") or "").lower() == "error":
            declared = "data_gap"
            reasons.append("uzi_pipeline_error")
            missing.extend(pipeline.get("data_gaps") or [])
    normalized["degraded"] = declared != "available"
    normalized["quality_status"] = declared
    normalized["degrade_reasons"] = list(dict.fromkeys(str(item).strip() for item in reasons if str(item).strip()))
    normalized["missing_fields"] = list(dict.fromkeys(str(item).strip() for item in missing if str(item).strip()))
    facts["availability"] = declared
    return normalized


def normalize_snapshot_quality(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    snapshot_type = str(snapshot.get("snapshot_type") or "")
    dimension = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    if dimension is not None:
        normalized = _parse_native_quality(snapshot, dimension)
        sector_types = {"macro", "industry", "policy"}
    else:
        normalized = _parse_host_quality(snapshot)
        sector_types = {"sector", "policy", "macro"}
    has_symbol = bool(str(normalized.get("symbol") or "").strip())
    sector = normalized.get("sector") or snapshot_type in sector_types
    normalized["scope"] = "sector" if not has_symbol and sector else "symbol"
    period = normalized.get("data_period") or normalized.get("snapshot_date")
    normalized["data_period"] = str(period) if period else None
    return normalized


def positive_dimension_value(value: object) -> bool:
    if missing_dimension_value(value) or isinstance(value, bool):
        return False
    text = str(value)
    number = parse_python_float(text.replace(",", ""))
    # The existing rule treats display strings such as 1.82万亿 as observed.
    return number > 0 if number is not None else bool(text.strip())


_COLLECTION_PRIORITY = (
    "degraded",
    "rate_limited",
    "provider_unavailable",
    "parse_failed",
    "no_data",
    "data_gap",
)


@dataclass(frozen=True)
class CollectionQuality:
    types: list[str]
    status: str
    counts: dict[str, int]
    degraded: bool
    reasons: list[str]


def summarize_collection_quality(snapshots: Sequence[Mapping[str, Any]]) -> CollectionQuality:
    """Summarize normalized snapshots in encounter order, including the no-data case."""
    counts: dict[str, int] = {}
    types: dict[str, None] = {}
    reasons: dict[str, None] = {}
    for snapshot in snapshots:
        if kind := snapshot.get("snapshot_type"):
            types[str(kind)] = None
        quality = snapshot["quality_status"]
        counts[quality] = counts.get(quality, 0) + 1
        if quality in UNAVAILABLE_QUALITY_STATUSES:
            detail = snapshot["degrade_reasons"]
            reason = (
                snapshot.get("degrade_reason") or (detail[0] if detail else None) or "snapshot_degraded"
            )
            reasons[str(reason)] = None
    if "available" in counts:
        status = "degraded" if reasons else "available"
    else:
        status = next((key for key in _COLLECTION_PRIORITY if key in counts), "no_data")
    return CollectionQuality(list(types), status, counts, bool(reasons) or not snapshots, list(reasons))
