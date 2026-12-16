"""Run authorized research stages under one collection or recovery lease."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, cast

from pydantic import JsonValue
from sqlalchemy.orm import Session

from research_system.common.failures import record_runtime_failure
from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.configuration.settings import Settings
from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
    CollectionStage,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.market_data.research_collection import recover_research_documents
from research_system.runtime.domain_packs.providers import Cancellation

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


def archive_failure_code(exc: Exception) -> JsonValue:
    # An injected archive or postfetch provider can expose its own optional code.
    return cast(JsonValue, getattr(exc, "code", type(exc).__name__))


def parse_archive_seconds(settings: object | None, key: str, default: int) -> float:
    """Read one archive limit, respecting explicit overrides on external settings."""
    try:
        value = os.environ.get(f"UZI_{key.upper()}", str(default))
        # Settings forbids extra fields. Only external configurations can override these limits.
        if settings is not None and type(settings) is not Settings:
            value = getattr(settings, key, value)
        seconds = float(value)
    except (TypeError, ValueError):
        # A malformed override uses the original per-limit default, even if the env value is valid.
        seconds = float(default)
    return seconds


@dataclass
class CollectionArchive:
    coordinator: MarketDataCollectionCoordinator

    def budget_seconds(self, symbol_count: int) -> float:
        settings = self.coordinator.settings
        per_symbol = parse_archive_seconds(settings, "research_archive_per_symbol_seconds", 360)
        max_seconds = parse_archive_seconds(settings, "research_archive_max_seconds", 3600)
        count = max(1, int(symbol_count or 1))
        bounded_max = max(600.0, max_seconds)
        return min(max(600.0, count * max(60.0, per_symbol)), bounded_max)

    def run_stages(
        self,
        job_id: str,
        *,
        worker_id: str,
        cancellation: Cancellation,
        recovery: bool = False,
        deadline_at: float | None = None,
        task_ids: Iterable[str] = (),
    ) -> dict[str, dict[str, JsonValue]]:
        task_ids = tuple(task_ids)
        coordinator = self.coordinator

        def owns_worker(session: Session) -> bool:
            if recovery:
                return coordinator.leases.fence_agent_worker(session, job_id, worker_id)
            return coordinator.leases.fence_collection_worker(
                session, job_id, worker_id, allow_cancel_requested=True,
            )

        with coordinator.database.session() as session:
            # Fence in SQL before loading SQLite's naive lease timestamp into the identity map.
            if not owns_worker(session) or cancellation.is_set():
                return {}
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return {}
            request = CollectionJobRequest.from_db(job.request_json)
            # Explicit Agent recovery is its own opt-in.
            if not (recovery or request.include_research_archive):
                return {}
            targeted_documents = bool(request.research_document_requests)
            symbol_count = len(parse_values(job.symbols_json)) or 1

        started_at = timestamp_iso(datetime.now(UTC))
        deadline = deadline_at if deadline_at is not None else monotonic() + self.budget_seconds(symbol_count)
        run = ArchiveRun(
            coordinator, job_id, cancellation, recovery, task_ids, owns_worker, started_at, deadline,
        )
        # Agent recovery has already performed native acquisition. Targeted requests
        # only authorize the requested originals, never a rewrite of their facts.
        if not recovery and not targeted_documents:
            run.collect_native_sources()
        with coordinator.database.session() as session:
            if not owns_worker(session):
                return run.results
        run.recover_documents()
        run.collect_evidence(targeted_documents)
        return run.results


StageProgress = Callable[[Mapping[str, JsonValue]], None]
StageAction = Callable[[StageProgress], Mapping[str, JsonValue]]
StageSource = Callable[..., Mapping[str, JsonValue]]


@dataclass(slots=True)
class ArchiveRun:
    """One worker's claimed task set, shared deadline and independent stage receipts."""

    coordinator: MarketDataCollectionCoordinator
    job_id: str
    cancellation: Cancellation
    recovery: bool
    task_ids: tuple[str, ...]
    owns_worker: Callable[[Session], bool]
    started_at: str
    deadline: float
    results: dict[str, dict[str, JsonValue]] = field(default_factory=dict, init=False)
    stage_starts: dict[str, str | None] = field(default_factory=dict, init=False)

    def persist(
        self,
        progress: Mapping[str, JsonValue],
        *,
        status: str = "running",
        stage_name: CollectionStage = "research_archive",
    ) -> None:
        with self.coordinator.database.session() as session:
            if not self.owns_worker(session):
                return
            job = cast(MarketDataCollectionJob, session.get(MarketDataCollectionJob, self.job_id))
            now = datetime.now(UTC)
            # Skipped stages have no start, even when a sibling consumed the entire budget.
            if stage_name not in self.stage_starts:
                self.stage_starts[stage_name] = None if status == "not_run" else timestamp_iso(now)
            stage: dict[str, JsonValue] = {
                "status": status,
                **progress,
                "pipeline_started_at": self.started_at,
                "started_at": self.stage_starts[stage_name],
            }
            if status != "running":
                stage["completed_at"] = timestamp_iso(now)
            self.results[stage_name] = stage
            job.checkpoint_json = {**parse_record(job.checkpoint_json), stage_name: stage}
            durable = CollectionJobProgress.from_db(job.progress_json)
            durable.record_stage(stage_name, stage)
            job.progress_json = durable.to_db()
            job.updated_at = now

    def skip_reason(self, enabled: bool) -> str | None:
        if self.cancellation.is_set():
            return "collection_cancelled"
        if monotonic() >= self.deadline:
            return "research_deadline_exceeded"
        if not enabled:
            return "injected_transport_not_configured"
        return None

    def run_stage(self, stage_name: CollectionStage, action: StageAction, *, enabled: bool) -> None:
        if stage_name == "native_postfetch":
            operation = "market.postfetch"
        elif stage_name == "research_archive":
            operation = "market.archive"
        else:
            operation = "market.research_stage"
            # Acquisition and archive were fenced by the caller. Each follow-up
            # needs a fresh check because the previous provider may have blocked.
            with self.coordinator.database.session() as session:
                if not self.owns_worker(session):
                    return
        reason = self.skip_reason(enabled)
        if reason:
            self.persist({"reason_code": reason}, status="not_run", stage_name=stage_name)
            return

        def record_progress(progress: Mapping[str, JsonValue]) -> None:
            self.persist(progress, stage_name=stage_name)

        archive = stage_name == "research_archive"
        initial: dict[str, JsonValue] = {"completed": 0, "active": None} if archive else {}
        self.persist(initial, stage_name=stage_name)
        try:
            result = action(self.persist if archive else record_progress)
            if archive:
                status = "cancelled" if self.cancellation.is_set() else "partial" if result["failed"] else "succeeded"
            else:
                status = str(result.get("status") or "partial")
            self.persist(result, status=status, stage_name=stage_name)
        except Exception as exc:  # noqa: BLE001 - isolate the failing provider and retain other stages' receipts
            record_runtime_failure(operation, exc)
            self.persist(
                {"reason_code": archive_failure_code(exc), "message": str(exc)},
                status="failed", stage_name=stage_name,
            )

    def collect_native_sources(self) -> None:
        from research_system.market_data.native_postfetch import (
            run_collection_postfetch,
        )

        owner = self.coordinator
        live = owner._uses_native_collector and owner.archive_collector is None
        postfetch: StageSource = run_collection_postfetch
        self.run_stage(
            "native_postfetch",
            lambda progress: postfetch(
                owner.database, job_id=self.job_id, registry=owner.registry,
                settings=owner.settings or Settings.from_env(), task_ids=self.task_ids,
                deadline_at=self.deadline, cancellation=self.cancellation,
                write_fence=self.owns_worker, sources=owner.postfetch_sources, progress_callback=progress,
            ),
            enabled=live or owner.postfetch_sources is not None,
        )

    def recover_documents(self) -> None:
        owner = self.coordinator
        self.run_stage(
            "research_archive",
            lambda progress: recover_research_documents(
                owner.database, job_id=self.job_id,
                settings=owner.settings or Settings.from_env(), registry=owner.registry,
                cancellation=self.cancellation, archive_collector=owner.archive_collector,
                progress_callback=progress, max_duration_seconds=max(0, self.deadline - monotonic()),
                task_ids=self.task_ids,
            ),
            enabled=True,
        )

    def collect_evidence(self, targeted_documents: bool) -> None:
        from research_system.market_data.company_profile_rebuild import (
            has_company_profile_rebuild,
            run_company_profile_dependency_rebuild,
        )
        if targeted_documents:
            return
        from research_system.market_data.quant_auxiliary import (
            collect_job_quant_auxiliary_inputs,
        )
        from research_system.market_data.research_enrichment import (
            run_research_enrichment,
        )

        owner = self.coordinator
        live = owner._uses_native_collector and owner.archive_collector is None
        provider = owner.research_provider
        if provider is None and live and owner.settings is not None:
            from research_system.runtime.providers.provider_registry import (
                ProviderRegistry,
            )

            provider = ProviderRegistry(owner.settings).default()

        enrich: StageSource = run_research_enrichment
        self.run_stage(
            "research_enrichment",
            lambda progress: enrich(
                owner.database, job_id=self.job_id, registry=owner.registry, provider=provider,
                deadline_at=self.deadline, cancellation=self.cancellation, progress_callback=progress,
                write_fence=self.owns_worker, task_ids=self.task_ids,
            ),
            enabled=provider is not None,
        )
        selected: Callable[..., bool] = has_company_profile_rebuild
        if selected(owner.database, job_id=self.job_id, registry=owner.registry, task_ids=self.task_ids):
            rebuild: StageSource = run_company_profile_dependency_rebuild
            self.run_stage(
                "company_profile_dependency_rebuild",
                lambda progress: rebuild(
                    owner.database, job_id=self.job_id, registry=owner.registry, collector=owner.collector,
                    settings=owner.settings, deadline=self.deadline, cancellation=self.cancellation,
                    write_fence=self.owns_worker, progress_callback=progress, task_ids=self.task_ids,
                ),
                enabled=True,
            )
        auxiliary: StageSource = collect_job_quant_auxiliary_inputs
        self.run_stage(
            "native_quant_auxiliary",
            lambda progress: auxiliary(
                owner.database, job_id=self.job_id, registry=owner.registry, deadline=self.deadline,
                cancellation=self.cancellation, source=owner.quant_auxiliary_source, progress_callback=progress,
                recovery=self.recovery, task_ids=self.task_ids,
            ),
            enabled=live or owner.quant_auxiliary_source is not None,
        )
