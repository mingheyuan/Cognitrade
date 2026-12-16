"""Read-only projection of the pinned UZI field registry and validator semantics.

Acquisition, persistence and telemetry share this projection. Importing the
vendored pipeline itself would initialize providers, so literals are read by AST.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from collections.abc import Callable, Mapping, Sized
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import TypedDict, cast

_LOGGER = logging.getLogger(__name__)
FieldRegistry = dict[str, dict[str, list[str]]]
EVIDENCE_INSUFFICIENT = "证据不足"


@lru_cache(maxsize=1)
def native_field_contracts() -> tuple[FieldRegistry, tuple[str | None, ...], str]:
    root = (
        Path(__file__).resolve().parents[2]
        / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/lib/pipeline"
    )
    registry = (root / "fetchers/registry.py").read_bytes()
    validators = (root / "validators.py").read_bytes()
    declarations = next(
        node.value
        for node in ast.parse(registry).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "FETCHER_REGISTRY"
    )
    # The pinned declaration is a dictionary of calls. Only read its literal fields.
    registry_node = cast(ast.Dict, declarations)
    contracts: FieldRegistry = {}
    for key, entry in zip(registry_node.keys, registry_node.values, strict=True):
        call = cast(ast.Call, entry)
        contracts[ast.literal_eval(cast(ast.expr, key))] = {
            kw.arg: ast.literal_eval(kw.value)
            for kw in call.keywords
            if kw.arg in {"required", "optional"}
        }
    sentinels = next(
        ast.literal_eval(node.value)
        for node in ast.parse(validators).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "EMPTY_SENTINELS"
            for target in node.targets
        )
    )
    return (
        contracts,
        sentinels,
        "uzi-vendored:" + hashlib.sha256(registry + validators).hexdigest()[:16],
    )


def native_contract_data(
    payload: Mapping[str, object],
) -> tuple[str, dict[str, object]]:
    """Choose the same retained native data root used by report projection."""
    raw = payload.get("raw")
    envelope = payload.get("_uzi_raw_result")
    envelope_data = envelope.get("data") if isinstance(envelope, Mapping) else None
    match raw, envelope_data:
        case Mapping(), _ if raw:
            return "raw.", dict(raw)
        case _, Mapping():
            return "_uzi_raw_result.data.", dict(envelope_data)
        case Mapping(), _:
            return "raw.", dict(raw)
        case _:
            return "", dict(payload)


def native_empty_value(value: object) -> bool:
    """Native emptiness plus the user-requested insufficient-evidence label."""
    match value:
        case None:
            return True
        case str():
            token = value.strip()
            return not token or token == EVIDENCE_INSUFFICIENT or token in native_field_contracts()[1]
        case list() | tuple() | set() | dict():
            return len(value) == 0
        case _:
            return False


def _window_days(coverage: Mapping[str, object]) -> int | None:
    try:
        start = date.fromisoformat(cast(str, coverage["start"]))
        end = date.fromisoformat(cast(str, coverage["end"]))
    except (KeyError, TypeError, ValueError) as exc:
        # A missing or malformed provider window cannot prove an empty observation.
        _LOGGER.warning("native_fields.invalid_window type=%s", type(exc).__name__)
        return None
    return (end - start).days


def _parse_governance_proof(
    data: Mapping[str, object], coverage: Mapping[str, object]
) -> dict[str, str]:
    if (
        coverage.get("policy") == "executive_holder_type_g_v1"
        and coverage.get("query_status") == "success"
        and coverage.get("filter") == "holder_type == 'G'"
        and coverage.get("executive_trades_count") == 0
        and "insider_trades_1y" in data
        and data.get("insider_trades_1y") in ([], None)
    ):
        return {"insider_trades_1y": "governance_verified_no_executive_trades_1y"}
    return {}


def _parse_events_proof(
    data: Mapping[str, object], coverage: Mapping[str, object]
) -> dict[str, str]:
    days = _window_days(coverage)
    if days is None:
        return {}
    complete = (
        coverage.get("catalog_complete") is True
        and coverage.get("signal_extraction_complete") is True
        and days >= 179
        and isinstance(data.get("disclosures_count"), int)
        and data["disclosures_count"] == coverage.get("fetched_count")
    )
    if not complete:
        return {}
    allowed: dict[str, str] = {}
    if "catalyst" in data and data.get("catalyst") in ([], None):
        allowed["catalyst"] = "events_verified_no_catalyst_keyword_match"
    if "warnings" in data and data.get("warnings") in ([], None):
        allowed["warnings"] = "events_verified_no_warning_keyword_match"
    if (
        data.get("observation_status") == "verified_empty"
        and data["disclosures_count"] == 0
        and "event_timeline" in data
        and data.get("event_timeline") in ([], None)
    ):
        allowed["event_timeline"] = "events_verified_no_disclosure_in_window"
    return allowed


def _parse_trap_proof(
    data: Mapping[str, object], coverage: Mapping[str, object]
) -> dict[str, str]:
    if (
        coverage.get("policy") == "trap-quant-and-search-guard-v1"
        and coverage.get("complete_assessment") is True
        and coverage.get("quant_signals_hit") == 0
        and coverage.get("social_signals_hit") == 0
    ):
        allowed: dict[str, str] = {}
        if "pump_dump_signals" in data and data.get("pump_dump_signals") in ([], None):
            allowed["pump_dump_signals"] = "trap_verified_no_pump_dump_signals"
        if "warning_flags" in data and data.get("warning_flags") in ([], None):
            allowed["warning_flags"] = "trap_verified_no_warning_flags"
        return allowed
    return {}


def _parse_lhb_proof(
    data: Mapping[str, object], coverage: Mapping[str, object]
) -> dict[str, str]:
    days = _window_days(coverage)
    if days is None:
        return {}
    date_complete = coverage.get("date_query_complete") is True or (
        coverage.get("calendar_complete") is True
        and coverage.get("listing_queries_complete") is True
    )
    complete = (
        date_complete and coverage.get("seat_queries_complete") is True and days >= 29
    )
    if not complete:
        return {}
    allowed: dict[str, str] = {}
    if (
        data.get("observation_status") == "verified_empty"
        and data.get("lhb_count_30d") == 0
    ):
        for key in ("lhb_records", "matched_youzi"):
            if isinstance(data.get(key), list) and not data[key]:
                allowed[key] = "lhb_verified_no_listing_in_window"
    matching = data.get("matched_youzi_query_status")
    if (
        isinstance(matching, Mapping)
        and matching.get("status") == "success"
        and matching.get("method") == "native_uzi_seat_keywords"
        and matching.get("result_count") == 0
        and matching.get("seat_record_count")
        == coverage.get("result_count")
        == len(cast(Sized, data.get("lhb_records") or []))
        and isinstance(data.get("matched_youzi"), list)
        and not data["matched_youzi"]
    ):
        allowed.setdefault("matched_youzi", "lhb_verified_no_known_youzi_match")
    return allowed


_ProofReader = Callable[[Mapping[str, object], Mapping[str, object]], dict[str, str]]
_PROOFS: dict[str, tuple[str, _ProofReader]] = {
    "11_governance": ("insider_trades_coverage", _parse_governance_proof),
    "15_events": ("events_query_coverage", _parse_events_proof),
    "16_lhb": ("lhb_query_coverage", _parse_lhb_proof),
    "18_trap": ("trap_coverage", _parse_trap_proof),
}


def _parse_proof(
    spec: tuple[str, _ProofReader], data: Mapping[str, object]
) -> dict[str, str]:
    key, read = spec
    coverage = data.get(key)
    return read(data, coverage) if isinstance(coverage, Mapping) else {}


def native_allowed_empty_fields(
    dimension: str, payload: Mapping[str, object]
) -> dict[str, str]:
    """Only explicit, query-proved omissions are eligible for these dimensions."""
    proof = _PROOFS.get(dimension)
    if proof is None:
        return {}
    _, data = native_contract_data(payload)
    return _parse_proof(proof, data)


class NativeFieldQuality(TypedDict):
    quality: str
    missing_required: list[str]
    missing_optional: list[str]
    data_gaps: list[str]
    present_fields: list[str]
    allowed_empty_fields: dict[str, str]
    empty_value_policy: str
    required_fields: list[str]
    optional_fields: list[str]
    field_contract_basis: str
    native_contract_version: str
    native_prefix: str


def native_field_quality(
    dimension: str, payload: Mapping[str, object]
) -> NativeFieldQuality:
    """Pinned field rules plus the explicit, proved LHB no-event exception."""
    contracts, _, version = native_field_contracts()
    spec = contracts[dimension]
    prefix, data = native_contract_data(payload)
    required, optional = list(spec.get("required", ())), list(spec.get("optional", ()))
    proof = _PROOFS.get(dimension)
    allowed = _parse_proof(proof, data) if proof is not None else {}
    missing_required = [
        key
        for key in required
        if key not in allowed and (key not in data or native_empty_value(data[key]))
    ]
    missing_optional = [
        key
        for key in optional
        if key not in allowed and (key not in data or native_empty_value(data[key]))
    ]
    if not missing_required and not missing_optional:
        quality = "full"
    elif not missing_required:
        quality = "partial"
    elif len(missing_required) == len(required):
        quality = "missing"
    else:
        quality = "partial"
    return {
        "quality": quality,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "data_gaps": missing_required + missing_optional,
        "present_fields": [
            key
            for key in required + optional
            if key in data and (key in allowed or not native_empty_value(data[key]))
        ],
        "allowed_empty_fields": allowed,
        "empty_value_policy": (
            "lhb_query_proof_v1"
            if dimension == "16_lhb"
            else "events_query_proof_v1"
            if dimension == "15_events"
            and isinstance(data.get("events_query_coverage"), Mapping)
            else "governance_insider_proof_v1"
            if dimension == "11_governance"
            and isinstance(data.get("insider_trades_coverage"), Mapping)
            else "trap_verified_clean_v1"
            if dimension == "18_trap" and isinstance(data.get("trap_coverage"), Mapping)
            else "native_uzi"
        ),
        "required_fields": required,
        "optional_fields": optional,
        "field_contract_basis": "native_uzi",
        "native_contract_version": version,
        "native_prefix": prefix,
    }
