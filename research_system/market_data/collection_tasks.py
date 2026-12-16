"""Persist one equity collection attempt with an independent savepoint per native result."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

from pydantic import ValidationError

from research_system.common.records import parse_record, parse_values
from research_system.market_data.collection_reuse import (
    can_reuse_existing,
    profile_dependencies_pending,
)
from research_system.market_data.contracts import (
    CollectionStatus,
    DimensionCoverage,
    SnapshotIngestInput,
    SnapshotStatus,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.historical import (
    HistoricalCapability,
    capability_for_dimension,
    historical_provider_revision,
    is_safe_degradation_manifest,
)
from research_system.market_data.ingestion import (
    SnapshotIngestionError,
    SnapshotIngestionService,
    observe_snapshot,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataSnapshot,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import SnapshotResolver
from research_system.runtime.event_store import (
    record_runtime_failure,
    telemetry_enabled,
)

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


class DeriveIngest(Protocol):
    def __call__(
        self,
        repository: MarketDataRepository,
        *,
        packet: Mapping[str, Any],
        task: MarketDataCollectionTask,
        as_of_date: date,
        registry: DimensionRegistry,
    ) -> SnapshotIngestInput: ...


class CollectionSpec(TypedDict):
    id: str
    job_id: str
    symbol: str
    market: str
    exchange_timezone: str
    dimension: str
    start_date: date
    end_date: date


SnapshotIndex = dict[tuple[str, str, date], dict[str, Any]]


def symbol_key(symbol: str) -> str:
    upper = str(symbol or "").strip().upper()
    digits = "".join(character for character in upper if character.isdigit())
    return digits[-6:] if len(digits) >= 6 else upper


def date_range(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def collection_failure_details(exc: Exception, *, stage: str) -> tuple[str, str, bool]:
    """Return stable, non-sensitive diagnostics suitable for persistence."""

    if isinstance(exc, ValidationError):
        issues: list[str] = []
        for item in exc.errors(include_url=False, include_input=False)[:5]:
            location = ".".join(str(part) for part in item.get("loc") or ()) or "$"
            issue_type = str(item.get("type") or "validation_error")
            issues.append(f"{location}[{issue_type}]")
        suffix = f": {', '.join(issues)}" if issues else ""
        return (
            f"{stage}_validation_error",
            f"{stage} validation failed{suffix}"[:4000],
            False,
        )
    if isinstance(exc, SnapshotIngestionError):
        return (
            f"{stage}_rejected",
            f"{stage} rejected the snapshot ({exc.__class__.__name__})",
            False,
        )
    return (
        f"{stage}_unexpected_error",
        f"{stage} failed with {exc.__class__.__name__}",
        True,
    )

@dataclass(frozen=True, slots=True)
class ReuseSnapshot:
    coverage: DimensionCoverage
    snapshot: MarketDataSnapshot


@dataclass(frozen=True, slots=True)
class NativeInput:
    snapshot_type: str
    snapshot: Mapping[str, Any]
    derivation: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class MissingResult:
    historical: bool


COLLECTION_OUTCOMES = {
    "available": ("succeeded", "available"),
    "verified_empty": ("succeeded", "verified_empty"),
    "partial": ("partial", "partial"),
    "retryable_failure": ("failed", "provider_unavailable"),
    "unavailable": ("degraded", "historical_unavailable"),
}


DayState = ReuseSnapshot | HistoricalCapability | Exception | MissingResult | NativeInput


@dataclass(slots=True)
class TaskAttempt:
    coordinator: MarketDataCollectionCoordinator
    task: MarketDataCollectionTask
    repository: MarketDataRepository
    ingestion: SnapshotIngestionService
    resolver: SnapshotResolver
    snapshots: SnapshotIndex
    provider_errors: dict[date, Exception]
    results: list[str] = field(init=False, default_factory=list)
    finished_dates: list[str] = field(init=False, default_factory=list)
    retryable: bool = field(init=False, default=False)
    last_error_code: str | None = field(init=False, default=None)
    last_error_message: str | None = field(init=False, default=None)

    def record_day(self, result: MarketDataCollectionTaskResult) -> None:
        self.repository.session.add(result)
        self.track_progress(result)

    def track_progress(self, result: MarketDataCollectionTaskResult) -> None:
        self.results.append(result.status)
        self.finished_dates.append(result.as_of_date.isoformat())
        self.retryable = self.retryable or result.retryable

    def finish_attempt(self) -> None:
        task = self.task
        attempt = task.attempt_count
        task.retryable = self.retryable
        if self.results and all(result in {"succeeded", "skipped"} for result in self.results):
            task.status = CollectionStatus.SUCCEEDED.value
        elif any(result in {"succeeded", "skipped", "partial", "degraded"} for result in self.results):
            task.status = CollectionStatus.PARTIAL.value
        else:
            task.status = CollectionStatus.FAILED.value
        succeeded = task.status == CollectionStatus.SUCCEEDED.value
        task.last_error_code = None if succeeded else self.last_error_code or "collection_incomplete"
        task.last_error_message = (
            None if succeeded else self.last_error_message or "一个或多个日期的 UZI 原生数据源未返回可用结果"
        )
        task.next_retry_at = (
            datetime.now(UTC) + timedelta(seconds=min(60, 2**attempt))
            if self.retryable and attempt < task.max_attempts
            else None
        )
        checkpoint: dict[str, object] = {"attempt": attempt, "finished_dates": self.finished_dates}
        if revision := historical_provider_revision(task.dimension):
            checkpoint["historical_provider_revision"] = revision
        task.checkpoint_json = checkpoint
        task.lease_owner = None
        task.lease_until = None
        task.updated_at = datetime.now(UTC)
        task.completed_at = datetime.now(UTC)


@dataclass(slots=True)
class CollectionDay:
    attempt: TaskAttempt
    as_of: date
    started_at: datetime = field(init=False, default_factory=lambda: datetime.now(UTC))

    def select_source(self) -> DayState:
        owner = self.attempt
        coordinator = owner.coordinator
        task = owner.task
        session = owner.repository.session
        historical = self.as_of != coordinator._local_today(task.exchange_timezone)
        coverage = owner.resolver.coverage(
            symbol=task.symbol,
            market=task.market,
            as_of_date=self.as_of,
            exchange_timezone=task.exchange_timezone,
        )
        item = next(row for row in coverage.dimensions if row.dimension == task.dimension)
        job = session.get(MarketDataCollectionJob, task.job_id)
        capability = capability_for_dimension(task.dimension)
        existing = session.get(MarketDataSnapshot, item.snapshot_id) if item.snapshot_id is not None else None
        if can_reuse_existing(
            coordinator,
            item,
            existing,
            dimension=task.dimension,
            historical=historical,
            as_of_date=self.as_of,
            mode=job.mode if job is not None else "force_all",
            dependency_pending=task.dimension in profile_dependencies_pending(session, coverage),
        ):
            # A successful reuse decision already requires a persisted snapshot.
            return ReuseSnapshot(item, cast(MarketDataSnapshot, existing))
        if historical and not capability.can_reconstruct:
            return capability
        kind = coordinator.registry.get(task.dimension).snapshot_type
        native = owner.snapshots.get((symbol_key(task.symbol), kind, self.as_of))
        packet = (
            native.get("_pit_native_derivation")
            if native is not None and task.dimension in {"3_macro", "14_moat"}
            else None
        )
        error = None if packet else owner.provider_errors.get(self.as_of)
        if error is not None:
            return error
        if native is None:
            return MissingResult(historical)
        return NativeInput(kind, native, packet)

    def persist_date(self) -> None:
        match self.select_source():
            case ReuseSnapshot() as reuse:
                self.record_reuse(reuse)
            case HistoricalCapability() as capability:
                self.disclose_unavailable(capability)
            case Exception() as error:
                self.record_provider_failure(error)
            case MissingResult(historical):
                self.record_missing(historical)
            case NativeInput() as native:
                self.persist_native(native)

    def record_reuse(self, reuse: ReuseSnapshot) -> None:
        owner = self.attempt
        if telemetry_enabled():
            observe_snapshot(
                reuse.snapshot,
                registry=owner.coordinator.registry,
                usage="collection_reused",
                evidence=owner.repository.list_snapshot_evidence(reuse.snapshot.id),
                series=owner.repository.list_snapshot_series_points(reuse.snapshot.id),
            )
        degraded = reuse.coverage.degraded
        owner.record_day(
            MarketDataCollectionTaskResult(
                task_id=owner.task.id,
                as_of_date=self.as_of,
                attempt=owner.task.attempt_count,
                status="skipped",
                provider_status="existing_degraded_resolution" if degraded else "existing_report_ready",
                snapshot_id=reuse.coverage.snapshot_id,
                metrics_json={
                    "reason": "existing_safe_resolution",
                    "degraded": degraded,
                    "collection_outcome": "unavailable" if degraded else "available",
                },
                retryable=False,
                started_at=self.started_at,
            )
        )

    def persist_gap(self, reason: str, message: str, attempted_reconstruction: bool) -> str:
        task = self.attempt.task
        gap = self.attempt.coordinator.adapter.disclosed_gap(
            symbol=task.symbol,
            market=task.market,
            exchange_timezone=task.exchange_timezone,
            dimension=task.dimension,
            as_of_date=self.as_of,
            reason_code=reason,
            message=message,
            collection_task_id=task.id,
            provider_attempt_id=f"{task.id}:{task.attempt_count}",
            attempted_reconstruction=attempted_reconstruction,
        )
        return self.attempt.ingestion.ingest(gap).id

    def disclose_unavailable(self, capability: HistoricalCapability) -> None:
        task = self.attempt.task
        snapshot_id = self.persist_gap(
            "historical_source_current_only", "该维度的数据源只提供当前状态，历史日已自动降级并从评分中排除", False
        )
        self.attempt.record_day(
            MarketDataCollectionTaskResult(
                task_id=task.id,
                as_of_date=self.as_of,
                attempt=task.attempt_count,
                status="degraded",
                provider_status="historical_unavailable",
                snapshot_id=snapshot_id,
                metrics_json={
                    "excluded_from_scoring": True,
                    "historical_strategy": capability.strategy,
                    "collection_outcome": "unavailable",
                    "reason_code": "historical_source_current_only",
                    "message": "该数据源没有历史归档；当前值未被写入历史快照",
                },
                retryable=False,
                started_at=self.started_at,
            )
        )

    def record_provider_failure(self, error: Exception) -> None:
        task = self.attempt.task
        snapshot_id = self.persist_gap(
            "provider_error",
            "UZI 采集器本次调用失败；按原生结果契约记录为空维度，不再由 Cognitrade 扩展契约重复阻断",
            False,
        )
        kind = error.__class__.__name__
        self.attempt.record_day(
            MarketDataCollectionTaskResult(
                task_id=task.id,
                as_of_date=self.as_of,
                attempt=task.attempt_count,
                status="failed",
                provider_status="provider_error",
                error_code=kind,
                error_message="采集器调用失败；详细上游文本未持久化以避免泄露敏感信息",
                snapshot_id=snapshot_id,
                metrics_json={
                    "raw_data_present": False,
                    "collection_outcome": "retryable_failure",
                    "reason_code": "collector_provider_error",
                    "message": f"采集器调用失败（{kind}）；可在上游恢复后定向重试",
                },
                retryable=True,
                started_at=self.started_at,
            )
        )
        self.attempt.last_error_code = "provider_error"
        self.attempt.last_error_message = f"采集器调用失败（{kind}）；详细上游文本未持久化以避免泄露敏感信息"

    def record_missing(self, historical: bool) -> None:
        task = self.attempt.task
        message = "历史采集器未返回该维度结果；可定向重试" if historical else f"采集结果缺少 {task.dimension}"
        snapshot_id = self.persist_gap(
            "collector_result_missing", message if historical else f"UZI {message}", historical
        )
        result = MarketDataCollectionTaskResult(
            task_id=task.id,
            as_of_date=self.as_of,
            attempt=task.attempt_count,
            status="failed",
            provider_status="missing_result",
            error_code="collector_result_missing",
            error_message=message,
            snapshot_id=snapshot_id,
            retryable=True,
            started_at=self.started_at,
        )
        if historical:
            result.metrics_json = {
                "excluded_from_scoring": False,
                "attempted_reconstruction": True,
                "collection_outcome": "retryable_failure",
                "reason_code": "collector_result_missing",
            }
        self.attempt.record_day(result)
        self.attempt.last_error_code = result.error_code
        self.attempt.last_error_message = message

    def adapt_snapshot(self, source: NativeInput) -> SnapshotIngestInput:
        owner = self.attempt
        task = owner.task
        if source.derivation:
            if task.dimension == "3_macro":
                from research_system.market_data.macro_derivation import (
                    macro_derivation_ingest as derive_ingest,
                )
            else:
                from research_system.market_data.moat_derivation import (
                    moat_derivation_ingest as derive_ingest,
                )
            derive = cast(DeriveIngest, derive_ingest)
            return derive(
                owner.repository,
                packet=source.derivation,
                task=task,
                as_of_date=self.as_of,
                registry=owner.coordinator.registry,
            )
        return owner.coordinator.adapter.adapt(
            source.snapshot,
            symbol=task.symbol,
            market=task.market,
            exchange_timezone=task.exchange_timezone,
            as_of_date=self.as_of,
            collection_task_id=task.id,
            provider_attempt_id=f"{task.id}:{task.attempt_count}",
        )

    def persist_native(self, source: NativeInput) -> None:
        owner = self.attempt
        stage = "adapter"
        try:
            # Roll back evidence as well as the snapshot on failure, without losing earlier dates.
            with owner.repository.session.begin_nested():
                ingest = self.adapt_snapshot(source)
                stage = "ingestion"
                persisted = owner.ingestion.ingest(ingest)
                if source.derivation:
                    if owner.task.dimension == "3_macro":
                        from research_system.market_data.macro_derivation import (
                            validate_persisted_macro as validate_derived,
                        )
                    else:
                        from research_system.market_data.moat_derivation import (
                            validate_persisted_moat as validate_derived,
                        )
                    validate = cast(
                        Callable[[MarketDataRepository, MarketDataSnapshot, Mapping[str, Any]], None],
                        validate_derived,
                    )
                    validate(owner.repository, persisted, source.derivation)
                result = self.parse_result(source, ingest, persisted)
                owner.repository.session.add(result)
        except Exception as exc:  # noqa: BLE001 - persist a per-date failure after the savepoint rolls back
            record_runtime_failure("market.persist_day", exc)
            self.record_failure(source, exc, stage)
        else:
            owner.track_progress(result)
            if result.status != "succeeded":
                owner.last_error_code = result.error_code
                owner.last_error_message = result.error_message

    def record_failure(self, source: NativeInput, exc: Exception, stage: str) -> None:
        from research_system.market_data.macro_derivation import MacroDependencyError
        from research_system.market_data.moat_derivation import MoatDependencyError

        task = self.attempt.task
        if source.derivation and isinstance(exc, (MoatDependencyError, MacroDependencyError)):
            code, message, retryable = (
                exc.reason,
                "历史原生派生依赖或重放绑定验证未通过；本次未写入派生结果，修复依赖后可显式重试。",
                False,
            )
            provider_status = "derivation_refused"
            metrics = {"missing_dependency": True, "reason_code": code, "refresh_on_dependency_change": True}
        else:
            code, message, retryable = collection_failure_details(exc, stage=stage)
            provider_status = f"{stage}_error"
            metrics = {}
        self.attempt.record_day(
            MarketDataCollectionTaskResult(
                task_id=task.id,
                as_of_date=self.as_of,
                attempt=task.attempt_count,
                status="failed",
                provider_status=provider_status,
                error_code=code,
                error_message=message,
                retryable=retryable,
                metrics_json=metrics,
                started_at=self.started_at,
            )
        )
        self.attempt.last_error_code = code
        self.attempt.last_error_message = message

    def parse_result(
        self, source: NativeInput, ingest: SnapshotIngestInput, persisted: MarketDataSnapshot
    ) -> MarketDataCollectionTaskResult:
        task = self.attempt.task
        query = parse_record(persisted.query_manifest_json)
        validation = persisted.validation_json or {}
        complete = persisted.status in {SnapshotStatus.AVAILABLE.value, SnapshotStatus.VERIFIED_EMPTY.value}
        outcome = str(query.get("collection_outcome") or "").strip() or (
            "available" if complete else "unavailable"
        )
        safe = is_safe_degradation_manifest(persisted.query_manifest_json)
        errors = parse_values(validation.get("errors"))
        audit = parse_values(validation.get("audit_errors"))
        quality = str(source.snapshot.get("quality_status") or "")
        status, provider_status = COLLECTION_OUTCOMES.get(outcome, ("data_gap", quality or persisted.status))
        disclosure = (
            query.get("partial_disclosure")
            or query.get("verified_empty_disclosure")
            or query.get("provider_failure")
            or query.get("degradation")
            or {}
        )
        reason = disclosure.get("reason_code")
        message = disclosure.get("message")
        if not message and status != "succeeded":
            message = "; ".join(errors or audit)[:4000]
        retryable = (
            outcome == "retryable_failure"
            or disclosure.get("retryable") is True
            or (
                not complete
                and not safe
                and quality in {"provider_unavailable", "rate_limited", "parse_failed", "degraded", "data_gap"}
            )
        )
        metrics = {
            "content_hash": persisted.content_hash,
            "evidence_grade": persisted.evidence_grade,
            "raw_data_present": bool(ingest.payload.get("raw")),
            "native_available": bool(ingest.validation.get("native_available")),
            "validation_passed": bool(validation.get("passed")),
            "audit_passed": not audit,
            "audit_errors": audit[:50],
            "degraded": safe,
            "excluded_from_scoring": safe,
            "collection_outcome": outcome,
            "reason_code": reason,
            "message": message,
            "field_coverage": query.get("field_coverage") or {},
            "source_trace": query.get("source_trace") or [],
        }
        if source.derivation:
            key = f"{source.snapshot_type}_derivation"
            metrics[key] = {k: v for k, v in query.get(key, {}).items() if k != "recording"}
        return MarketDataCollectionTaskResult(
            task_id=task.id,
            as_of_date=self.as_of,
            attempt=task.attempt_count,
            status=status,
            provider_status=provider_status,
            snapshot_id=persisted.id,
            metrics_json=metrics,
            error_code=collection_result_error(status, reason, safe),
            error_message=None if status == "succeeded" else message,
            retryable=retryable,
            started_at=self.started_at,
        )


def collection_result_error(status: str, reason: str | None, safe: bool) -> str | None:
    if status == "succeeded":
        return None
    if status == "partial":
        return "historical_partial"
    if reason in {
        "normalization_or_derivation_missing",
        "bounded_archive_gap",
        "moat_basic_dependency_missing",
        "moat_archive_dependency_missing",
        "macro_basic_dependency_missing",
        "macro_archive_dependency_missing",
    }:
        return reason
    if safe:
        return "historical_unavailable"
    return reason or "provider_data_gap"
