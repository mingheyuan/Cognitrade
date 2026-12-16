"""Shared rules for historical evidence and partial snapshot recovery."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

from research_system.common.records import (
    parse_optional_mapping,
    parse_record,
    parse_values,
)
from research_system.common.timeutil import parse_digit_date, parse_optional_date

from ..quality import missing_dimension_value

if TYPE_CHECKING:
    from research_system.adapters.vendors.provider_registry import (
        VendorProviderRegistry,
    )

_HISTORICAL_RECOVERY_POLICY_VERSION = "pit_recovery_whitelist_v1"
_HISTORICAL_RECOVERY_DATE_KEYS = frozenset(
    {
        "date",
        "trade_date",
        "end_date",
        "ann_date",
        "f_ann_date",
        "publish_date",
        "published_at",
        "report_date",
        "report_period",
        "timestamp",
        "trade_dt",
        "list_date",
        "unlock_date",
        "start_date",
        "latest_lhb_date",
        "latest_historical_lhb_date",
    }
)


RecoveryStatus = Literal["passed", "rejected", "disabled_in_historical_mode"]


class RecoveryReceipt(TypedDict):
    policy_version: str
    status: RecoveryStatus
    dimension: str
    as_of_date: str
    accepted_fields: list[str]
    dropped_fields: list[dict[str, object]]
    provider_id: NotRequired[str]
    rejection_reason: NotRequired[str]


@dataclass(frozen=True)
class RecoverySource:
    metadata: dict[str, object]
    provider_id: str

    @classmethod
    def from_provider(cls, payload: Mapping[str, object], default_provider_id: str) -> RecoverySource:
        raw = payload.get("source")
        source = dict(raw) if isinstance(raw, dict) else {}
        return cls(source, str(source.get("provider_id") or source.get("source_id") or default_provider_id))


def parse_recovery_facts(payload: Mapping[str, object]) -> dict[str, object]:
    facts = payload.get("facts")
    return facts if isinstance(facts, dict) else {}


def record_recovery_failure(
    snapshot: Mapping[str, object], dimension: str, provider_id: str,
    as_of_date: date | None, error_type: str,
) -> dict[str, object]:
    failed = append_recovery_failure(snapshot, provider_id, error_type)
    if as_of_date is None:
        return failed
    return reject_historical_recovery(
        failed, dimension=dimension, as_of_date=as_of_date, rejection_reason=error_type,
    )


def parse_native_timeout(snapshot: Mapping[str, Any]) -> bool:
    return bool(
        (snapshot.get("facts") or {}).get("_uzi_raw_result", {}).get("_timeout")
    )


def parse_recovery_date(value: object) -> date | None:
    match value:
        case datetime():
            return value.date()
        case date():
            return value
    text = str(value).strip()
    if len(text) >= 8 and text[:8].isdigit():
        return parse_digit_date(text[:8])
    return parse_optional_date(text)


def parse_bar_rejection(name: str, rows: Sequence[object], day: date) -> str | None:
    for value in rows:
        row = parse_optional_mapping(value)
        if row is None:
            return f"invalid_{name}_bar"
        bar_day = parse_recovery_date(row.get("date") or row.get("trade_date"))
        if bar_day is None or bar_day > day:
            return f"{name}_bar_date_invalid_or_future"
    return None


def find_future_dated_paths(
    obj: object,
    as_of_date: date,
    *,
    prefix: str = "",
) -> list[str]:
    violations: list[str] = []
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_text = str(key)
            path = f"{prefix}.{key_text}" if prefix else key_text
            if key_text in _HISTORICAL_RECOVERY_DATE_KEYS and not isinstance(
                value, (Mapping, list, tuple)
            ):
                parsed = parse_recovery_date(value)
                if parsed is not None and parsed > as_of_date:
                    violations.append(f"{path}={parsed.isoformat()}")
            elif isinstance(value, (Mapping, list, tuple)):
                violations.extend(
                    find_future_dated_paths(value, as_of_date, prefix=path)
                )
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            if isinstance(item, (Mapping, list, tuple)):
                violations.extend(
                    find_future_dated_paths(
                        item, as_of_date, prefix=f"{prefix}[{idx}]"
                    )
                )
    return violations


def build_recovery_receipt(
    *,
    status: RecoveryStatus,
    dimension: str,
    as_of_date: date,
    accepted_fields: Sequence[str] = (),
    dropped_fields: Sequence[Mapping[str, object]] | None = None,
    rejection_reason: str | None = None,
    provider_id: str | None = None,
) -> RecoveryReceipt:
    receipt: RecoveryReceipt = {
        "policy_version": _HISTORICAL_RECOVERY_POLICY_VERSION,
        "status": status,
        "dimension": dimension,
        "as_of_date": as_of_date.isoformat(),
        "accepted_fields": list(accepted_fields),
        "dropped_fields": [dict(item) for item in (dropped_fields or ())],
    }
    if provider_id:
        receipt["provider_id"] = provider_id
    if rejection_reason:
        receipt["rejection_reason"] = rejection_reason
    return receipt


def attach_recovery_receipt(
    snapshot: Mapping[str, Any],
    receipt: Mapping[str, Any],
) -> dict[str, object]:
    # Must stay top-level (NOT inside facts) so historical_failure_snapshot()
    # preserves its facts-free check on rejected/disabled timeout envelopes.
    updated = dict(snapshot)
    updated["historical_recovery_receipt"] = dict(receipt)
    return updated


def reject_historical_recovery(
    snapshot: Mapping[str, Any],
    *,
    dimension: str,
    as_of_date: date,
    rejection_reason: str,
    recovery: Mapping[str, Any] | None = None,
    provider_id: str | None = None,
    dropped_fields: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    traced = (
        append_recovery_trace(snapshot, recovery)
        if recovery is not None
        else dict(snapshot)
    )
    receipt = build_recovery_receipt(
        status="rejected",
        dimension=dimension,
        as_of_date=as_of_date,
        accepted_fields=[],
        dropped_fields=dropped_fields,
        rejection_reason=rejection_reason,
        provider_id=provider_id,
    )
    return attach_recovery_receipt(traced, receipt)


def disable_historical_recovery(
    snapshot: Mapping[str, Any],
    *,
    dimension: str,
    as_of_date: date,
    reason: str,
) -> dict[str, object]:
    receipt = build_recovery_receipt(
        status="disabled_in_historical_mode",
        dimension=dimension,
        as_of_date=as_of_date,
        accepted_fields=[],
        rejection_reason=reason,
    )
    return attach_recovery_receipt(snapshot, receipt)


def replace_failed_result(
    snapshot: Mapping[str, Any],
    *,
    symbol: str,
    recovered_data: Mapping[str, Any],
    recovery_source: Mapping[str, Any],
    recovery_provider_id: str,
    extra_envelope: Mapping[str, Any] | None = None,
    always_update_source: bool = False,
) -> dict[str, object]:
    updated = dict(snapshot)
    facts = _parse_facts(updated)
    original_raw = facts.get("_uzi_raw_result")
    is_timeout_or_empty = isinstance(original_raw, Mapping) and (
        bool(original_raw.get("_timeout"))
        or bool(original_raw.get("error"))
        or not isinstance(original_raw.get("data"), Mapping)
        or not original_raw.get("data")
    )
    if is_timeout_or_empty:
        facts["_uzi_recovery_original_result"] = original_raw
        envelope: dict[str, object] = {
            "ticker": symbol,
            "data": dict(recovered_data),
            "source": recovery_provider_id,
            "_source": dict(recovery_source),
            "fallback": True,
        }
        if extra_envelope:
            envelope.update(dict(extra_envelope))
        facts["_uzi_raw_result"] = envelope
        updated["facts"] = facts
    if always_update_source or is_timeout_or_empty:
        updated["source"] = dict(recovery_source)
        updated["primary_source"] = dict(recovery_source)
    return updated


def append_recovery_failure(
    snapshot: Mapping[str, Any],
    provider_id: str,
    error_type: str,
) -> dict[str, object]:
    failed = dict(snapshot)
    failed["source_trace"] = [
        *_parse_trace(snapshot),
        {
            "provider_id": provider_id,
            "source_id": provider_id,
            "status": "provider_unavailable",
            "fallback": True,
            "error_type": str(error_type or "ProviderError"),
        },
    ]
    return failed


def append_recovery_trace(
    snapshot: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> dict[str, object]:
    traced = dict(snapshot)
    recovery_trace = _parse_trace(recovery)
    source = recovery.get("source")
    if not recovery_trace and isinstance(source, dict):
        recovery_trace = [
            {
                "provider_id": source.get("provider_id"),
                "source_id": source.get("source_id"),
                "status": str(
                    _parse_facts(recovery).get("availability") or "data_gap"
                ),
                "fallback": True,
            }
        ]
    traced["source_trace"] = [
        *_parse_trace(snapshot),
        *recovery_trace,
    ]
    return traced


def _merge_missing_values(current: object, incoming: object) -> tuple[object, bool]:
    """Recursively fill only absent values and report whether anything changed."""

    if isinstance(current, dict) and isinstance(incoming, dict):
        merged = dict(current)
        changed = False
        for key, value in incoming.items():
            if key in merged:
                merged_value, field_changed = _merge_missing_values(merged[key], value)
                if field_changed:
                    merged[key] = merged_value
                    changed = True
            elif not missing_dimension_value(value):
                merged[key] = value
                changed = True
        return merged, changed
    if missing_dimension_value(current) and not missing_dimension_value(incoming):
        return incoming, True
    return current, False


def merge_recovered_fields(
    snapshot: Mapping[str, Any],
    *,
    recovery: Mapping[str, Any],
    projected: Mapping[str, object],
    partial_reason: str,
    force_fields: set[str] | None = None,
    allowed_empty_fields: set[str] | None = None,
) -> dict[str, object]:
    facts = _parse_facts(snapshot)
    changed_fields: list[str] = []
    forced = force_fields if force_fields is not None else set()
    accepted_empty = allowed_empty_fields if allowed_empty_fields is not None else set()
    for field, value in projected.items():
        current = facts.get(field)
        has_verified_empty = field in accepted_empty and (field not in facts or current != value)
        if has_verified_empty or (field in forced and not missing_dimension_value(value) and current != value):
            merged, changed = value, True
        else:
            merged, changed = _merge_missing_values(current, value)
        if changed:
            facts[field] = merged
            changed_fields.append(field)
    if not changed_fields:
        return append_recovery_trace(snapshot, recovery)

    facts["availability"] = "available"
    facts["_recovery_reason"] = partial_reason
    merged_snapshot = dict(snapshot)
    merged_snapshot.update(
        {
            "facts": facts,
            "quality_status": "available",
            "degraded": False,
            "degrade_reason": None,
            "fallback_applied": True,
            **_parse_recovery_sources(snapshot, recovery, changed_fields),
        }
    )
    return merged_snapshot


def _parse_facts(snapshot: Mapping[str, Any]) -> dict[str, object]:
    return parse_record(snapshot.get("facts"))


def _parse_trace(snapshot: Mapping[str, Any]) -> list[object]:
    return parse_values(snapshot.get("source_trace"))


def _parse_recovery_sources(
    snapshot: Mapping[str, Any], recovery: Mapping[str, Any], changed_fields: Sequence[str],
) -> dict[str, object]:
    supplied = recovery.get("source")
    source = dict(supplied) if isinstance(supplied, dict) else {}
    provider_id = str(source.get("provider_id") or source.get("source_id") or "provider_recovery")
    previous = parse_values(snapshot.get("fallback_sources"))
    if source:
        previous.append(source)
    fields = parse_record(snapshot.get("field_sources"))
    fields.update(dict.fromkeys(changed_fields, provider_id))
    return {
        "fallback_sources": previous,
        "field_sources": fields,
        "source_trace": [*_parse_trace(snapshot), *_parse_trace(recovery)],
    }


@dataclass(frozen=True)
class RecoveryStages:
    qualitative: Mapping[str, object]
    playwright: Mapping[str, object]
    strict: Mapping[str, object]
    agent_evidence: Mapping[str, object]

    @classmethod
    def disabled(cls, profile: str, reason: str) -> RecoveryStages:
        stage = {
            "schema_version": "uzi-3.9.4-agent-os-v1",
            "profile": profile,
            "enabled": False,
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "attempts": [],
            "disabled_reason": reason,
        }
        strict = dict(stage)
        if reason == "native_uzi_payload_unavailable":
            strict.update(
                {
                    "schema_version": "uzi-3.9.4-suggested-fix-loop-v1",
                    "critical_cleared": False,
                    "exhausted": True,
                    "exhausted_reason": reason,
                    "round_limit": None,
                }
            )
        return cls(stage, dict(stage), strict, dict(stage))


def _parse_recovery_symbol(row: Mapping[str, object]) -> str:
    return str(row.get("symbol") or "").strip()


def select_recovery_inputs(
    snapshots: list[dict[str, Any]],
    symbols: list[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    # Whole-symbol pipeline failures must not be rebuilt one dimension at a time.
    failed = {
        symbol
        for row in snapshots
        if row["facts"].get("_uzi_symbol_route_failed") is True
        and (symbol := _parse_recovery_symbol(row))
    }
    return (
        [row for row in snapshots if _parse_recovery_symbol(row) not in failed],
        [symbol for symbol in symbols if str(symbol).strip() not in failed],
    )


def parse_recovery_summary(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    qualitative: Mapping[str, Any] | None = None,
    playwright: Mapping[str, Any] | None = None,
    agent_evidence: Mapping[str, Any] | None = None,
    strict: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    strict_payload = parse_record(strict)
    attempts = []
    for snapshot in snapshots:
        facts = parse_recovery_facts(snapshot)
        recovery = facts.get("_uzi_recovery")
        if isinstance(recovery, dict):
            attempts.append(
                {
                    "stage": "mx_ddgs",
                    "symbol": snapshot.get("symbol"),
                    "snapshot_type": snapshot.get("snapshot_type"),
                    "status": recovery.get("status"),
                    "source_id": recovery.get("source"),
                    "query": recovery.get("query"),
                }
            )
        playwright_fact = facts.get("_uzi_playwright_recovery")
        if isinstance(playwright_fact, dict):
            attempts.append(
                {
                    "stage": "playwright",
                    "symbol": snapshot.get("symbol"),
                    "snapshot_type": snapshot.get("snapshot_type"),
                    "status": playwright_fact.get("status"),
                    "source_ids": playwright_fact.get("source_ids"),
                    "trigger_reason": playwright_fact.get("trigger_reason"),
                }
            )
    return {
        "schema_version": "uzi-3.9.4-agent-os-v1",
        "stage_order": [
            "primary_providers",
            "integrity_check",
            "mx_api",
            "ddgs",
            "playwright",
            "suggested_fix_loop",
            "qualitative_agent_evidence",
            "integrity_recheck",
        ],
        "order": ["mx_api", "ddgs", "playwright"],
        "attempted": int(strict_payload.get("attempted") or 0) + len(attempts),
        "succeeded": int(strict_payload.get("succeeded") or 0)
        + sum(row.get("status") == "available" for row in attempts),
        "failed": int(strict_payload.get("failed") or 0)
        + sum(row.get("status") != "available" for row in attempts),
        "attempts": [*parse_values(strict_payload.get("attempts")), *attempts],
        "strict_stage": strict_payload,
        "qualitative_stage": parse_record(qualitative),
        "playwright_stage": parse_record(playwright),
        "qualitative_agent_evidence_stage": parse_record(agent_evidence),
    }


class RecoveryHandler(Protocol):
    def __call__(
        self,
        *,
        snapshot: dict[str, object],
        query: str,
        symbol: str | None,
        provider_registry: VendorProviderRegistry | None,
        as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
    ) -> dict[str, object]: ...


class RecoveryProjector(Protocol):
    def __call__(
        self,
        *,
        snapshot: Mapping[str, object],
        symbol: str,
        recovery: Mapping[str, object],
        as_of_date: date | None,
    ) -> dict[str, object]: ...


@dataclass(frozen=True)
class ProviderRecovery:
    dimension: str
    failure_source: str
    load: Callable[
        [str, str, VendorProviderRegistry | None, date | None, datetime | None],
        tuple[dict[str, object] | None, str | None],
    ]
    project: RecoveryProjector

    def __call__(
        self,
        *,
        snapshot: dict[str, object],
        query: str,
        symbol: str | None,
        provider_registry: VendorProviderRegistry | None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
    ) -> dict[str, object]:
        if not symbol:
            if as_of_date is None:
                return snapshot
            return reject_historical_recovery(
                snapshot,
                dimension=self.dimension,
                as_of_date=as_of_date,
                rejection_reason="missing_symbol",
            )
        recovery, error_type = self.load(
            query, symbol, provider_registry, as_of_date, cutoff_at
        )
        if recovery is None:
            return record_recovery_failure(
                snapshot,
                self.dimension,
                self.failure_source,
                as_of_date,
                error_type or "ProviderError",
            )
        return self.project(
            snapshot=snapshot, symbol=symbol, recovery=recovery, as_of_date=as_of_date
        )
