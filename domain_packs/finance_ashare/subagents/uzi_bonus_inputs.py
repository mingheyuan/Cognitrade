"""Pure selection of frozen bonus inputs, shared with quant input binding.

Older projections used the first symbol-root mirror on any dimension. V5
prefers the selected bonus producer, including a real empty or null value.
This never manufactures observations, resolves newer snapshots, or mutates
the source/error envelope. Decisions remain inspectable outside native raw.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from typing import TYPE_CHECKING, cast

from research_system.common.records import parse_optional_record

if TYPE_CHECKING:
    from research_system.runtime.domain_packs.providers import BonusSelection

BONUS_PROJECTION_VERSION = "uzi-dim-result-v5"
SKILL_BONUS_PROJECTION_VERSION = "uzi-dim-result-v6"
SKILL_BONUS_PROJECTION_VERSIONS = frozenset(
    {SKILL_BONUS_PROJECTION_VERSION, "uzi-dim-result-v7", "uzi-dim-result-v8"}
)
BONUS_OWNERS = {"fund_managers": "fund_holders", "similar_stocks": "similar_stocks"}


_OWNED_VERSIONS = frozenset({BONUS_PROJECTION_VERSION, *SKILL_BONUS_PROJECTION_VERSIONS})


def _parse_fields(value: object) -> Mapping[str, object]:
    # Legacy projections omit optional envelopes or store null in their place.
    return cast(Mapping[str, object], value or {})


def uses_owned_bonus_inputs(rows: Iterable[Mapping[str, object]]) -> bool:
    return any(
        _parse_fields(row.get("facts")).get("_uzi_bonus_projection") in _OWNED_VERSIONS for row in rows
    )


def uses_skill_bonus_inputs(rows: Iterable[Mapping[str, object]]) -> bool:
    return any(
        _parse_fields(row.get("facts")).get("_uzi_bonus_projection") in SKILL_BONUS_PROJECTION_VERSIONS
        for row in rows
    )


def _skill_bonus_value(field: str, decision: BonusSelection) -> BonusSelection:
    """V6 stores the pipeline list separately from the frozen source and failure evidence."""
    value = decision.get("value")
    if not decision["present"] or not isinstance(value, dict):
        return decision
    data = value.get("data")
    pipeline = value.get("_pipeline")
    source = str(value.get("source") or "")
    keys = {field, "6_fund_holders"} if field == "fund_managers" else {field}
    if isinstance(data, dict) and (
        source in {"pipeline:timeout", "pipeline:worker"}
        or isinstance(pipeline, dict)
        and pipeline.get("dim_key") in keys
    ):
        return {
            **decision,
            "value": deepcopy(data.get(field, [])),
            "reason": "native_bonus_from_retained_pipeline_envelope",
        }
    return decision


def _blocked(facts: Mapping[str, object]) -> bool:
    limits = _parse_fields(facts.get("_uzi_transport_limitations"))
    return limits.get("bonus_status") == "not_fixed_historical"


def _decision(
    present: bool, value: object = None, *, reason: str, rows: Iterable[Mapping[str, object]]
) -> BonusSelection:
    ids = [cast(str | None, row.get("snapshot_id")) for row in rows]
    if present:
        return {"present": True, "value": deepcopy(value), "reason": reason, "snapshot_ids": ids}
    return {"present": False, "reason": reason, "snapshot_ids": ids}


def read_owner_observation(row: Mapping[str, object], key: str) -> BonusSelection | None:
    facts = _parse_fields(row.get("facts"))
    if _blocked(facts):
        return _decision(False, reason="owner_not_point_in_time_available", rows=[row])
    raw = _parse_fields(facts.get("_uzi_raw_result"))
    data = raw.get("data")
    if isinstance(data, dict) and key in data:
        return _decision(True, data[key], reason="selected_owner_data", rows=[row])
    spill = parse_optional_record(_parse_fields(facts.get("_uzi_top_level_fields")).get(key))
    if spill is not None and isinstance(present := spill.get("present"), bool):
        return _decision(
            present, spill.get("value"), reason="selected_owner_transport", rows=[row]
        )
    if raw.get("error") or raw.get("_timeout") or _parse_fields(raw.get("_pipeline")).get("error"):
        # A failed owner must not inherit a successful observation from a mirror.
        return _decision(False, reason="owner_failed_without_bonus_observation", rows=[row])
    return None


def _select_mirrors(rows: Sequence[Mapping[str, object]], key: str) -> BonusSelection:
    # Older databases can have the root observation only on another snapshot.
    mirrors: list[tuple[Mapping[str, object], object]] = []
    for row in rows:
        facts = _parse_fields(row.get("facts"))
        spill = parse_optional_record(_parse_fields(facts.get("_uzi_top_level_fields")).get(key))
        if not _blocked(facts) and spill is not None and spill.get("present") is True:
            mirrors.append((row, spill.get("value")))
    sources = [row for row, _ in mirrors]
    if mirrors and all(value == mirrors[0][1] for _, value in mirrors):
        return _decision(True, mirrors[0][1], reason="consistent_proven_mirrors", rows=sources)
    return _decision(False, reason="conflicting_mirrors" if mirrors else "not_observed", rows=sources)


def select_bonus_inputs(rows: Sequence[Mapping[str, object]]) -> dict[str, BonusSelection]:
    """Select from already symbol-scoped, immutable materialized snapshots."""
    selected: dict[str, BonusSelection] = {}
    for key, kind in BONUS_OWNERS.items():
        owners = [row for row in rows if row.get("snapshot_type") == kind]
        observations = [
            value for row in owners if (value := read_owner_observation(row, key)) is not None
        ]
        if observations:
            first = observations[0]
            consistent = all(
                (value["present"], value.get("value")) == (first["present"], first.get("value"))
                for value in observations
            )
            selected[key] = (
                first
                if consistent
                else _decision(False, reason="conflicting_owner_observations", rows=owners)
            )
        else:
            selected[key] = _select_mirrors(rows, key)
    if uses_skill_bonus_inputs(rows):
        return {key: _skill_bonus_value(key, decision) for key, decision in selected.items()}
    return selected
