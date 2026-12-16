"""Keep controller identity, observations and coverage together during recovery."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from research_system.common.records import parse_record

from ..quality import missing_dimension_value, parse_raw_result
from . import append_recovery_trace, merge_recovered_fields, parse_recovery_facts

_CONTROLLER_FIELDS = frozenset(
    {
        "pledge",
        "pledges",
        "actual_controller",
        "controller",
        "controller_pledge_coverage",
    }
)


def _parse_governance_fields(recovery_facts: Mapping[str, object]) -> dict[str, object]:
    return {
        "company_pledge_statistics": recovery_facts.get("company_pledge_statistics")
        or [],
        "insider_trades_1y": recovery_facts.get("insider_trades_1y") or [],
        "observation_status": recovery_facts.get("observation_status"),
        "source_coverage": recovery_facts.get("source_coverage") or {},
        "governance_evidence": recovery_facts.get("governance_evidence") or [],
        "browser_evidence": recovery_facts.get("browser_evidence") or {},
        "company_info": recovery_facts.get("info") or {},
        "banking_metrics": recovery_facts.get("banking_metrics") or {},
    }


def _parse_current_governance(
    snapshot: Mapping[str, Any],
) -> tuple[dict[str, object], dict[str, object]]:
    facts = parse_record(snapshot.get("facts"))
    envelope = parse_raw_result(snapshot)
    data = envelope.get("data") if envelope is not None else None
    return facts, dict(data) if isinstance(data, dict) else {}


def recover_governance_snapshot(
    *,
    snapshot: Mapping[str, object],
    recovery: Mapping[str, object],
) -> dict[str, object]:
    from research_system.adapters.vendors.controller_pledge import (
        sanitize_governance_pledge,
    )

    recovery_facts = parse_recovery_facts(recovery)
    projected = _parse_governance_fields(recovery_facts)
    # Older provider/cache payloads may still expose the pre-policy alias.
    # Classify it before recovery so it cannot mix with a derived observation.
    classified = sanitize_governance_pledge(recovery_facts)
    for field in (
        "pledge",
        "actual_controller",
        "controller",
        "controller_pledge_coverage",
        "company_pledge_statistics",
        "pledge_observations",
    ):
        if field in classified:
            projected[field] = classified[field]
    facts, native = _parse_current_governance(snapshot)
    current_facts = sanitize_governance_pledge(facts)
    current_native = sanitize_governance_pledge(native)
    if (
        current_native.get("pledge")
        or current_facts.get("pledge")
        or not classified.get("pledge")
    ):
        # A lower source cannot change coverage or identity for a verified ratio.
        projected = {
            key: value
            for key, value in projected.items()
            if key not in _CONTROLLER_FIELDS
        }
    else:
        # The ratio and its coverage must refer to the same controller.
        retained = {
            key: value for key, value in facts.items() if key not in _CONTROLLER_FIELDS
        }
        snapshot = {**snapshot, "facts": retained}
    if all(missing_dimension_value(value) for value in projected.values()):
        return append_recovery_trace(snapshot, recovery)
    return merge_recovered_fields(
        snapshot,
        recovery=recovery,
        projected=projected,
        partial_reason="uzi_governance_empty_public_evidence_recovery_applied",
    )
