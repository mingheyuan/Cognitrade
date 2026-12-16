from __future__ import annotations

"""Pure collection-job diagnostics used by API and UI summaries."""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from research_system.common.records import (
    iter_mappings,
    parse_optional_mapping,
    parse_record,
    parse_values,
)
from research_system.market_data.historical import (
    capability_for_dimension,
    historical_provider_revision,
)

_GAP_STATUSES = {"failed", "partial", "completed_partial", "data_gap"}
_ACTIVE_STATUSES = {
    "queued",
    "pending",
    "running",
    "processing",
    "leased",
    "cancelling",
}
_SUCCESS_STATUSES = {"completed", "succeeded", "published"}
_SKIPPED_STATUSES = {"skipped", "cancelled"}
_NON_BLOCKING_GAP_CODES = {"strict_contract_gap", "historical_partial"}
_NON_RETRYABLE_AUDIT_CODES = {"strict_contract_gap"}
_LEGACY_HISTORICAL_PROVIDER_GAP_CODES = {
    "historical_unavailable",
    "provider_data_gap",
}


_TIMEOUT = ("source_timeout", "acquisition", "数据源超时")
_UNAVAILABLE = ("source_unavailable", "acquisition", "数据源未返回")
_EVIDENCE_MARKERS = ("grade c evidence", "no a/b evidence", "evidence record", "evidence from")
_QUERY_MARKERS = ("query proof", "query_window", "required source", "查询证明")


def _failure_label(
    code: str,
    reason: str,
    message: str,
    *,
    source_failed: bool,
    source_timed_out: bool,
    missing_dependency: bool,
    raw_data_present: bool,
) -> tuple[str, str, str]:
    # A saved response may be an error envelope or an older usable snapshot.
    # Aggregate acquisition failure takes precedence over optional source errors.
    if source_failed:
        return _TIMEOUT if source_timed_out else _UNAVAILABLE
    if reason in {
        "moat_basic_dependency_missing", "moat_archive_dependency_missing",
        "macro_basic_dependency_missing", "macro_archive_dependency_missing",
    } or (reason.startswith(("moat_", "macro_")) and missing_dependency):
        return "missing_dependency", "derivation", "历史派生依赖缺失 · 补齐依赖后可定向重试"
    if reason == "normalization_or_derivation_missing":
        return reason, "normalization", "历史字段派生尚未完成"
    if reason == "bounded_archive_gap":
        return reason, "acquisition", "历史候选记录不足 · 非来源故障"
    if code == "historical_partial" and raw_data_present:
        return "partial_available", "acquisition", "UZI 核心可用 · 可选字段缺失"
    if code == "strict_contract_gap" and raw_data_present:
        return "audit_only", "audit", "UZI 可用 · 扩展审计提示"
    if source_timed_out:
        return _TIMEOUT
    if any(marker in message for marker in _EVIDENCE_MARKERS):
        return "evidence_gap", "audit", "UZI 可用 · 证据审计提示"
    if any(marker in message for marker in _QUERY_MARKERS):
        return "query_proof_gap", "audit", "UZI 可用 · 查询审计提示"
    if raw_data_present:
        return "normalization_gap", "normalization", "UZI 可用 · 字段审计提示"
    return _UNAVAILABLE


def classify_collection_failure(
    *,
    error_code: str | None,
    error_message: str | None,
    provider_status: str | None = None,
    metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify one failed slot without pretending raw data is absent.

    Collection has three independent gates: acquisition, normalization/query
    proof, and strict evidence/contract validation.  Returning this small
    stable taxonomy lets the API and UI explain which gate failed while the
    original sanitized diagnostic remains available for debugging.
    """

    code = str(error_code or "").strip().lower()
    message = str(error_message or "").strip()
    lowered = message.lower()
    provider = str(provider_status or "").strip().lower()
    metric_values = dict(metrics) if metrics else {}
    raw_data_present = bool(metric_values.get("raw_data_present"))
    reason = str(metric_values.get("reason_code") or code).strip().lower()
    outcome = str(metric_values.get("collection_outcome") or "").strip().lower()
    source_timed_out = any("timeout" in value for value in (code, provider, lowered))
    source_failed = (
        bool(
            {code, reason}
            & {
                "historical_provider_failure",
                "provider_error",
                "provider_data_gap",
                "collector_result_missing",
            }
        )
        or provider
        in {
            "provider_error",
            "provider_unavailable",
            "missing_result",
            "rate_limited",
            "parse_failed",
        }
        or outcome == "retryable_failure"
        or any("timeout" in value for value in (code, provider))
    )

    kind, stage, label = _failure_label(
        code, reason, lowered,
        source_failed=source_failed,
        source_timed_out=source_timed_out,
        missing_dependency=metric_values.get("missing_dependency") is True,
        raw_data_present=raw_data_present,
    )
    return {
        "failure_kind": kind,
        "failure_stage": stage,
        "failure_label": label,
        "raw_data_present": raw_data_present,
    }


def _value(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _status(item: Any) -> str:
    return str(_value(item, "status", "unknown") or "unknown").lower()


def _attempt(item: Any) -> int:
    return int(_value(item, "attempt_count", _value(item, "attempt", 0)) or 0)


def _max_attempts(item: Any) -> int:
    return max(1, int(_value(item, "max_attempts", 3) or 3))


def task_is_retryable(item: Any) -> bool:
    dimension = str(
        _value(item, "dimension", _value(item, "dimension_id", "")) or ""
    ).strip()
    provider_revision = historical_provider_revision(dimension)
    checkpoint = _value(item, "checkpoint_json", {})
    checkpoint = checkpoint if isinstance(checkpoint, Mapping) else {}
    provider_upgraded = bool(
        provider_revision
        and str(checkpoint.get("historical_provider_revision") or "")
        != provider_revision
        and str(_value(item, "last_error_code", "") or "").lower()
        in _LEGACY_HISTORICAL_PROVIDER_GAP_CODES
    )
    return bool(
        _status(item) in _GAP_STATUSES
        and str(_value(item, "last_error_code", "") or "").lower()
        not in _NON_RETRYABLE_AUDIT_CODES
        and (_value(item, "retryable", False) or provider_upgraded)
        and (provider_upgraded or _attempt(item) < _max_attempts(item))
    )


def task_is_blocked(item: Any) -> bool:
    return bool(
        _status(item) in _GAP_STATUSES
        and str(_value(item, "last_error_code", "") or "").lower()
        not in _NON_BLOCKING_GAP_CODES
        and not task_is_retryable(item)
    )


def _bucket_rows(
    tasks: Iterable[Any],
    *,
    key_name: str,
    fallback: str,
    limit: int = 12,
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for task in tasks:
        key = str(_value(task, key_name, "") or fallback)
        bucket = buckets.setdefault(
            key,
            {
                "key": key,
                "count": 0,
                "retryable_count": 0,
                "blocked_count": 0,
                "active_count": 0,
                "sample_message": None,
            },
        )
        bucket["count"] += 1
        if task_is_retryable(task):
            bucket["retryable_count"] += 1
        elif task_is_blocked(task):
            bucket["blocked_count"] += 1
        elif _status(task) in _ACTIVE_STATUSES:
            bucket["active_count"] += 1
        if not bucket["sample_message"]:
            message = _value(task, "last_error_message", _value(task, "error_message"))
            bucket["sample_message"] = str(message)[:500] if message else None
    return sorted(
        buckets.values(),
        key=lambda row: (-int(row["count"]), str(row["key"])),
    )[:limit]


def summarize_tasks(tasks: Iterable[Any]) -> dict[str, Any]:
    task_rows = list(tasks)
    statuses = Counter(_status(task) for task in task_rows)
    retryable = sum(task_is_retryable(task) for task in task_rows)
    blocked = sum(task_is_blocked(task) for task in task_rows)
    active = sum(_status(task) in _ACTIVE_STATUSES for task in task_rows)
    audit_only = sum(
        str(_value(task, "last_error_code", "") or "").lower()
        in _NON_BLOCKING_GAP_CODES
        and not task_is_retryable(task)
        for task in task_rows
    )
    succeeded = (
        sum(_status(task) in _SUCCESS_STATUSES for task in task_rows) + audit_only
    )
    skipped = sum(_status(task) in _SKIPPED_STATUSES for task in task_rows)
    return {
        "total": len(task_rows),
        "by_status": dict(statuses),
        "active": active,
        "succeeded": succeeded,
        "skipped": skipped,
        "audit_only": audit_only,
        "retryable_failed": retryable,
        "blocked_failed": blocked,
        "by_error_code": _bucket_rows(
            (task for task in task_rows if _status(task) in _GAP_STATUSES),
            key_name="last_error_code",
            fallback="unknown_error",
        ),
        "by_dimension": _bucket_rows(
            task_rows,
            key_name="dimension",
            fallback="unknown_dimension",
        ),
    }


@dataclass
class _FundCandidate:
    authoritative: bool
    symbols: set[str]
    gaps: dict[str, list[str]]
    items: dict[str, dict[str, str]]


def _parse_proposal_gaps(
    proposal: Mapping[str, Any], items: list[Mapping[str, Any]],
) -> list[str]:
    # Native disclosure omits some unsuccessful acquisitions from missing_dimensions.
    dimensions = _parse_dimensions(proposal.get("missing_dimensions"))
    dimensions.extend(
        str(item.get("dimension") or "")
        for item in items
        if str(item.get("status") or "").lower() == "data_gap"
        and str(item.get("dimension") or "").strip()
    )
    return dimensions


def _parse_candidate(checkpoint: Mapping[str, Any]) -> _FundCandidate:
    candidate = parse_optional_mapping(checkpoint.get("publication_candidate"))
    if candidate is None:
        return _FundCandidate(False, set(), {}, {})
    parsed = _FundCandidate(
        "bundles" in candidate or "missing_dimensions" in candidate, set(), {}, {},
    )
    for proposal in iter_mappings(parse_values(candidate.get("bundles") or candidate.get("scopes"))):
        role = proposal.get("asset_role")
        symbol = str(proposal.get("symbol") or "").strip().upper()
        # Legacy item selection compares the original role, disclosure folds case.
        if role == "fund":
            continue
        items = [item for item in proposal.get("items") or [] if isinstance(item, Mapping)]
        if proposal.get("symbol"):
            parsed.symbols.add(symbol)
        if "items" in proposal:
            parsed.items[symbol] = {
                str(item.get("dimension") or ""): str(item.get("status") or "").lower()
                for item in items if item.get("dimension")
            }
        if symbol and str(role or "").lower() != "fund":
            dimensions = _parse_proposal_gaps(proposal, items)
            if dimensions:
                parsed.gaps[symbol] = dimensions
    for raw_slot in parse_values(candidate.get("missing_dimensions")):
        slot = str(raw_slot or "").strip()
        if ":" in slot:
            symbol, dimension = slot.rsplit(":", 1)
            symbol = symbol.strip().upper()
            dimension = dimension.strip()
            if symbol and dimension:
                parsed.gaps.setdefault(symbol, []).append(dimension)
    return parsed


def _parse_dimensions(values: Iterable[object] | None) -> list[str]:
    if not values:
        return []
    return [str(item) for item in values if str(item).strip()]


def _parse_scope(raw: Mapping[str, Iterable[object]] | None) -> dict[str, list[str]]:
    if not raw:
        return {}
    return {
        str(symbol).strip().upper(): _parse_dimensions(dimensions)
        for symbol, dimensions in dict(raw).items()
        if str(symbol).strip()
    }


def _parse_checkpoint_gaps(checkpoint: Mapping[str, Any], candidate: _FundCandidate) -> dict[str, list[str]]:
    # Older checkpoints may have no candidate yet, or only report-blocking gaps.
    if candidate.authoritative:
        return candidate.gaps
    retry_scope = _parse_scope(checkpoint.get("retry_scope_by_symbol"))
    missing = _parse_scope(checkpoint.get("child_missing_by_symbol"))
    if missing or retry_scope:
        return missing or retry_scope
    return {
        str(holding.get("symbol") or "").strip().upper(): _parse_dimensions(holding["missing_dimensions"])
        for holding in parse_values(checkpoint.get("holdings"))
        if isinstance(holding, Mapping)
        and str(holding.get("symbol") or "").strip()
        and holding.get("missing_dimensions")
    }


def _parse_child_order(checkpoint: Mapping[str, Any]) -> dict[str, int]:
    child_ids = [
        str(child_id)
        for child_id in parse_values(checkpoint.get("child_job_ids"))
        if str(child_id).strip()
    ]
    for run in iter_mappings(
        parse_values(checkpoint.get("last_child_runs")) + parse_values(checkpoint.get("child_runs"))
    ):
        child_id = str(run.get("job_id") or "").strip()
        if child_id and child_id not in child_ids:
            child_ids.append(child_id)
    return {child_id: index for index, child_id in enumerate(child_ids)}


def latest_fund_child_tasks(
    *, checkpoint: Mapping[str, Any], child_tasks: Iterable[Any]
) -> dict[tuple[str, str], Any]:
    """Project every holding/dimension to its newest persisted child task."""

    child_order = _parse_child_order(checkpoint)
    latest: dict[tuple[str, str], Any] = {}
    latest_order: dict[tuple[str, str], int] = {}
    for fallback_order, task in enumerate(child_tasks, start=len(child_order)):
        symbol = str(_value(task, "symbol", "") or "").strip().upper()
        dimension = str(
            _value(task, "dimension", _value(task, "dimension_id", "")) or ""
        ).strip()
        if not symbol or not dimension:
            continue
        slot = (symbol, dimension)
        job_id = str(_value(task, "job_id", "") or "")
        order = child_order.get(job_id, -1 if child_order else fallback_order)
        if slot not in latest or order >= latest_order[slot]:
            latest[slot] = task
            latest_order[slot] = order
    return latest


@dataclass
class _FundEvidence:
    candidate: _FundCandidate
    tasks: dict[tuple[str, str], object]
    missing: dict[str, list[str]]
    profile_gaps: Mapping[str, list[str]]


def _parse_fund_evidence(checkpoint: Mapping[str, Any], tasks: Iterable[object]) -> _FundEvidence:
    candidate = _parse_candidate(checkpoint)
    latest = latest_fund_child_tasks(checkpoint=checkpoint, child_tasks=tasks)
    gaps = {
        symbol: [
            dimension for dimension in dimensions
            if candidate.items.get(symbol, {}).get(dimension) not in {"available", "verified_empty"}
        ]
        for symbol, dimensions in _parse_checkpoint_gaps(checkpoint, candidate).items()
    }
    for (symbol, dimension), task in latest.items():
        if (
            candidate.items.get(symbol, {}).get(dimension) not in {"available", "verified_empty"}
            and _status(task) == "failed"
            and task_is_retryable(task)
        ):
            gaps.setdefault(symbol, []).append(dimension)
    # A usable value produced against an obsolete profile is still stale.
    profiles = parse_record(checkpoint.get("profile_dependency_gaps"))
    for symbol, dimensions in profiles.items():
        gaps.setdefault(symbol, []).extend(dimensions)
    missing = {
        symbol: list(dict.fromkeys(dimensions))
        for symbol, dimensions in gaps.items()
        if dimensions
    }
    return _FundEvidence(candidate, latest, missing, profiles)


def fund_gap_dimensions(
    checkpoint: Mapping[str, Any],
    *,
    child_tasks: Iterable[Any] = (),
) -> dict[str, list[str]]:
    """One acquisition-gap projection for summaries and directed retries.

    A report-usable degraded envelope must not erase a failed source request.
    A selected available/verified-empty snapshot remains usable after a failed
    refresh; neither that failure nor audit-only partials invalidate evidence.
    Latest real failures fill gaps only when no usable item is selected.
    """
    return _parse_fund_evidence(checkpoint, child_tasks).missing


def fund_retryable_scope(
    *,
    checkpoint: Mapping[str, Any],
    child_tasks: Iterable[Any],
    symbols: Iterable[str] | None = None,
    dimensions: Iterable[str] | None = None,
) -> dict[str, list[str]]:
    """Return real retries plus missed first attempts with PIT input support.

    Native-eligible data gaps used to be omitted from fund dispatch entirely.
    No child task means not attempted, not a proven source/derivation failure.
    Inputs-only dimensions can acquire their historical inputs once; after a
    real result exists its typed retryability wins, so this does not turn a
    missing implementation into an endless provider retry.
    """

    evidence = _parse_fund_evidence(checkpoint, child_tasks)
    selected_symbols = set() if symbols is None else {
        str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()
    }
    selected_dimensions = set() if dimensions is None else {
        str(dimension).strip() for dimension in dimensions if str(dimension).strip()
    }
    return _select_retries(evidence, selected_symbols, selected_dimensions)


def _select_retries(
    evidence: _FundEvidence, selected_symbols: set[str], selected_dimensions: set[str],
) -> dict[str, list[str]]:
    scope: dict[str, list[str]] = {}
    for symbol, gap_rows in evidence.missing.items():
        if selected_symbols and symbol not in selected_symbols:
            continue
        for dimension in gap_rows:
            if selected_dimensions and dimension not in selected_dimensions:
                continue
            task = evidence.tasks.get((symbol, dimension))
            stale = dimension in evidence.profile_gaps.get(symbol, [])
            if task is None:
                eligible = capability_for_dimension(dimension).can_reconstruct
            else:
                eligible = (
                    stale and _status(task) not in _ACTIVE_STATUSES
                    and capability_for_dimension(dimension).can_reconstruct
                ) or task_is_retryable(task)
            if eligible:
                scope.setdefault(symbol, []).append(dimension)
    return dict(sorted(scope.items()))


def project_fund_parent_status(
    *,
    status: str,
    checkpoint: Mapping[str, Any],
    child_tasks: Iterable[Any] = (),
) -> str:
    """Project legacy successful parents with acquisition gaps as partial.

    New collection waves persist ``partial`` directly. Older rows may already
    be stored as ``succeeded`` because degraded slots were once counted as
    complete; projecting them on read keeps API/UI semantics consistent without
    rewriting historical records or frozen bundles.
    """

    normalized = str(status or "unknown").lower()
    if normalized == "succeeded" and fund_gap_dimensions(
        checkpoint, child_tasks=child_tasks
    ):
        return "partial"
    return normalized


_SLOT_COUNTS = (
    "ready_slots", "missing_slots", "retryable_slots", "blocked_slots",
    "active_slots", "unassessed_slots", "degraded_slots",
)


def _latest_results(rows: Iterable[object]) -> dict[str, object]:
    results: dict[str, object] = {}
    for result in rows:
        task_id = str(_value(result, "task_id", ""))
        previous = results.get(task_id)
        if previous is None or _attempt(result) >= _attempt(previous):
            results[task_id] = result
    return results


@dataclass(frozen=True)
class _SlotResult:
    degraded: bool
    positive: bool
    gap: bool
    has_snapshot: bool


def _parse_slot_result(task: object, results: Mapping[str, object]) -> _SlotResult:
    result = results.get(str(_value(task, "id", _value(task, "task_id", ""))))
    if result is not None and _attempt(result) != _attempt(task):
        result = None  # A previous attempt cannot settle the new one.
    metrics = parse_record(_value(result, "metrics_json", {}))
    outcome = str(metrics.get("collection_outcome") or "")
    degraded = (
        bool(metrics.get("degraded"))
        or _value(result, "provider_status") == "existing_degraded_resolution"
        or outcome in {"unavailable", "retryable_failure"}
    )
    has_snapshot = bool(_value(result, "snapshot_id"))
    positive = (
        task is not None
        and _status(task) in _SUCCESS_STATUSES | {"skipped"}
        and result is not None
        and has_snapshot
        and not degraded
        and (
            _status(result) in _SUCCESS_STATUSES
            or (_status(result) == "skipped" and outcome in {"available", "verified_empty"})
        )
    )
    gap = result is not None and _status(result) in _GAP_STATUSES | {"degraded"}
    return _SlotResult(degraded, positive, gap, has_snapshot)


@dataclass
class _PortfolioSlots:
    evidence: _FundEvidence
    results: Mapping[str, object]
    retries: Mapping[str, list[str]]
    configured: set[str]
    dimension_count: int

    def count_slot(
        self, symbol: str, dimension: str, counts: Counter[str], relevant_tasks: list[object],
    ) -> None:
        evidence = self.evidence
        candidate = evidence.candidate
        selected = symbol in candidate.symbols
        pending = dimension in evidence.profile_gaps.get(symbol, [])
        task = evidence.tasks.get((symbol, dimension))
        result = _parse_slot_result(task, self.results)
        missing = dimension in evidence.missing.get(symbol, [])
        if task is not None and _status(task) in _ACTIVE_STATUSES:
            counts["active_slots"] += 1
        elif selected and not missing:
            # Only compact historical candidates can prove readiness by omission.
            items = candidate.items.get(symbol)
            ready = items is None or items.get(dimension) in {"available", "verified_empty"}
            counts["ready_slots" if ready else "unassessed_slots"] += 1
        elif task is None and not selected and not pending:
            counts["unassessed_slots"] += 1
        elif not selected and result.positive and not pending:
            # A successful retry supersedes stale gaps in the absence of a candidate.
            counts["ready_slots"] += 1
        elif (
            missing or result.degraded or result.gap
            or (task is not None and _status(task) in _GAP_STATUSES)
        ):
            counts["missing_slots"] += 1
            counts["degraded_slots"] += int(result.degraded or selected or result.has_snapshot)
            if task is not None:
                relevant_tasks.append(task)
            retryable = dimension in self.retries.get(symbol, [])
            counts["retryable_slots" if retryable else "blocked_slots"] += 1
        else:
            counts["unassessed_slots"] += 1

    def count_holding(self, symbol: str, relevant_tasks: list[object]) -> dict[str, int]:
        candidate = self.evidence.candidate
        dimensions = self.configured or {
            dimension for task_symbol, dimension in self.evidence.tasks if task_symbol == symbol
        }
        # Diagnostics keep the first sample message encountered per error code.
        known = (
            dimensions
            | set(self.evidence.missing.get(symbol, []))
            | set(candidate.items.get(symbol, {}))
        )
        counts: Counter[str] = Counter()
        for dimension in known:
            self.count_slot(symbol, dimension, counts, relevant_tasks)
        remaining = max(0, self.dimension_count - len(known))
        compact = symbol in candidate.symbols and symbol not in candidate.items
        counts["ready_slots" if compact else "unassessed_slots"] += remaining
        return {key: counts[key] for key in _SLOT_COUNTS}


def _parse_wave(checkpoint: Mapping[str, Any]) -> tuple[int, list[str]]:
    child_runs = parse_values(checkpoint.get("child_runs"))
    active = [run for run in child_runs if _status(run) in _ACTIVE_STATUSES]
    runs = active or parse_values(checkpoint.get("last_child_runs"))
    records = [run for run in runs if isinstance(run, Mapping)]
    child_ids = {str(run.get("job_id") or "") for run in records}
    child_ids.discard("")
    attempt = max((int(run.get("attempt") or 0) for run in records), default=0)
    return attempt, sorted(child_ids)


def _parse_holding_symbols(checkpoint: Mapping[str, Any], top_n: int) -> tuple[int, list[str]]:
    holdings = parse_values(checkpoint.get("holdings"))
    total = max(top_n, int(checkpoint.get("child_total_count") or 0), len(holdings))
    symbols = dict.fromkeys(
        str(holding.get("symbol") or "").strip().upper()
        for holding in holdings
        if isinstance(holding, Mapping) and str(holding.get("symbol") or "").strip()
    )
    return total, list(symbols)


def summarize_fund_portfolio(
    *,
    checkpoint: Mapping[str, Any],
    child_tasks: Iterable[Any],
    dimensions_per_holding: int,
    top_n: int = 10,
    child_results: Iterable[Any] = (),
    dimension_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Count the entire portfolio, never infer readiness from absent work.

    A finished candidate records the selected snapshots' acquisition states,
    independently of native report permissibility. Before it exists, only
    persisted positive per-date results prove availability:
    the task's ``succeeded`` status also includes reused degraded snapshots.
    Unknown and active slots are not confirmed UZI gaps or blocked failures.
    """
    total_holdings, holding_symbols = _parse_holding_symbols(checkpoint, top_n)
    dimension_count = max(0, int(dimensions_per_holding))
    evidence = _parse_fund_evidence(checkpoint, child_tasks)
    retry_scope = _select_retries(evidence, set(), set())
    attempt, current_child_ids = _parse_wave(checkpoint)
    projection = _PortfolioSlots(
        evidence, _latest_results(child_results), retry_scope, set(dimension_ids), dimension_count,
    )
    by_holding = []
    totals: Counter[str] = Counter()
    relevant_tasks: list[object] = []
    for symbol in holding_symbols:
        row = projection.count_holding(symbol, relevant_tasks)
        by_holding.append({"symbol": symbol, "total_slots": dimension_count, **row})
        totals.update(row)
    total_slots = max(0, total_holdings * dimension_count)
    totals["unassessed_slots"] += (
        max(0, total_holdings - len(holding_symbols)) * dimension_count
    )
    diagnostics = summarize_tasks(relevant_tasks)
    return {
        "total_holdings": total_holdings,
        "ready_holdings": sum(
            row["ready_slots"] == dimension_count and dimension_count > 0
            for row in by_holding
        ),
        "dimensions_per_holding": dimension_count,
        "total_slots": total_slots,
        **{key: totals[key] for key in _SLOT_COUNTS},
        "by_holding": by_holding,
        "attempt": attempt,
        "current_child_job_ids": current_child_ids,
        "by_error_code": diagnostics["by_error_code"],
        "by_dimension": diagnostics["by_dimension"],
    }


__all__ = [
    "classify_collection_failure",
    "fund_gap_dimensions",
    "fund_retryable_scope",
    "latest_fund_child_tasks",
    "project_fund_parent_status",
    "summarize_fund_portfolio",
    "summarize_tasks",
    "task_is_blocked",
    "task_is_retryable",
]
