from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import (
    parse_optional_mapping,
    parse_record,
    parse_required_mapping,
    parse_values,
)
from research_system.common.timeutil import as_aware_utc
from research_system.market_data.bundles import native_transport_facts
from research_system.market_data.contracts import (
    DimensionCoverage,
    SnapshotIngestInput,
    canonical_hash,
    cutoff_at_for_date,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionRegistry,
)
from research_system.market_data.historical import capability_for_dimension
from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataEvidence,
    MarketDataSnapshot,
)
from research_system.market_data.native_projection import project_native_result
from research_system.market_data.recovery_evidence import (
    RecoverySource,
    parse_postfetch_observations,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_collection import recover_research_documents
from research_system.market_data.resolver import SnapshotResolver
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.domain_packs.finance import finance
from research_system.runtime.domain_packs.providers import (
    Cancellation,
    SnapshotCollector,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.platform.settings import Settings

if TYPE_CHECKING:
    from research_system.market_data.research_archive import ResearchDocumentStore

recover_uzi_draft_snapshots = finance.draft_recovery.recover_uzi_draft_snapshots
ResearchPipeline = Callable[[], Mapping[str, dict[str, Any]]]
_RESEARCH_STAGES = ("research_archive", "research_enrichment", "native_quant_auxiliary")
_BASIC_DEPENDENT_SNAPSHOT_TYPES = frozenset(
    {"macro", "industry", "futures", "policy"}
)


class DraftAgentRecoveryError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def recover_collection_job_draft(
    database: StrategyDatabase,
    *,
    job_id: str,
    settings: Settings,
    collector: SnapshotCollector | None = None,
    max_workers: int = 5,
    registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY,
    cancellation: Any | None = None,
    archive_collector: Any | None = None,
    research_pipeline: ResearchPipeline | None = None,
) -> dict[str, Any]:
    """Append Agent-recovered current-day snapshots for one collection job.

    The immutable rows selected by a previously published Bundle are never
    changed. Historical scopes retry only source-bounded PIT providers; live
    WebSearch/browser recovery remains disabled for those scopes.
    """

    provider_recovery = (
        _recover_with_scoped_providers(
            database,
            job_id=job_id,
            registry=registry,
            collector=collector,
            max_workers=max_workers,
            cancellation=cancellation,
        )
        if collector is not None
        else {
            "attempted_dimensions": 0,
            "persisted_snapshot_count": 0,
            "persisted_snapshots": [],
            "failures": [],
        }
    )
    prepared = load_draft_inputs(database, job_id=job_id, registry=registry)
    if not prepared["scopes"]:
        research_stages, research_summary = _recover_research_pipeline(
            database, job_id=job_id, settings=settings, registry=registry,
            cancellation=cancellation, archive_collector=archive_collector,
            research_pipeline=research_pipeline,
        )
        historical_attempted = int(provider_recovery.get("attempted_dimensions") or 0)
        historical_persisted = int(provider_recovery.get("persisted_snapshot_count") or 0)
        return {
            "schema_version": "uzi-3.9.4-data-center-agent-recovery-v1",
            "attempted": historical_attempted + research_summary["attempted"],
            "succeeded": historical_persisted + research_summary["succeeded"],
            "failed": max(0, historical_attempted - historical_persisted) + research_summary["failed"],
            "persisted_snapshot_count": historical_persisted + research_summary["persisted_snapshot_count"],
            "persisted_snapshots": [*parse_values(provider_recovery.get("persisted_snapshots")), *research_summary["persisted_snapshots"]],
            "skipped_historical_scopes": prepared["skipped_historical_scopes"],
            "historical_only": True,
            "disclosure": (
                "历史截面已重试可按截止日查询的结构化 provider；"
                "研究原文按来源发现、核验版本后归档；无法证明目标日版本的当前网页未回填历史"
            ),
            "coverage": [],
            "provider_recovery": provider_recovery,
            "integrity_before": None,
            "integrity_after": None,
            "stages": {
                **research_stages,
                **{
                stage: {
                    "enabled": False,
                    "attempted": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "disabled_reason": "live_source_not_pit_safe_use_research_archive",
                }
                for stage in (
                    "strict_recovery",
                    "qualitative_recovery",
                    "playwright_recovery",
                    "qualitative_agent_evidence",
                )
                },
            },
        }

    snapshots = prepared["snapshots"]
    before_hashes = {
        snapshot_identity(snapshot): canonical_hash(snapshot)
        for snapshot in snapshots
    }
    recovery = recover_uzi_draft_snapshots(
        snapshots,
        query="数据中心显式 Agent 补采：按 UZI 自查问题补齐真实来源",
        symbols=prepared["symbols"],
        profile="deep",
        settings=settings,
        cancellation=cancellation,
    )
    persisted = persist_recovered_snapshots(
        database,
        job_id=job_id,
        registry=registry,
        snapshots=snapshots,
        before_hashes=before_hashes,
        task_ids=prepared["task_ids"],
        allowed_scopes=prepared["scopes"],
        cancellation=cancellation,
        observation_store=_postfetch_observation_store(settings),
    )
    research_stages, research_summary = _recover_research_pipeline(
        database, job_id=job_id, settings=settings, registry=registry,
        cancellation=cancellation, archive_collector=archive_collector,
        research_pipeline=research_pipeline,
    )
    coverage = _coverage_after_recovery(
        database,
        registry=registry,
        scopes=prepared["scopes"],
    )
    return {
        "schema_version": "uzi-3.9.4-data-center-agent-recovery-v1",
        "attempted": int(recovery.get("attempted") or 0) + research_summary["attempted"],
        "succeeded": int(recovery.get("succeeded") or 0) + research_summary["succeeded"],
        "failed": int(recovery.get("failed") or 0) + research_summary["failed"],
        "persisted_snapshot_count": len(persisted) + research_summary["persisted_snapshot_count"],
        "persisted_snapshots": [*persisted, *research_summary["persisted_snapshots"]],
        "skipped_historical_scopes": prepared["skipped_historical_scopes"],
        "coverage": coverage,
        "provider_recovery": provider_recovery,
        "integrity_before": recovery.get("integrity_before"),
        "integrity_after": recovery.get("integrity_after"),
        "stages": {
            **research_stages,
            **{
            key: _compact_stage(recovery.get(key))
            for key in (
                "strict_recovery",
                "qualitative_recovery",
                "playwright_recovery",
                "qualitative_agent_evidence",
            )
            },
        },
    }


def _recover_research_pipeline(
    database, *, job_id, settings, registry, cancellation, archive_collector,
    research_pipeline: ResearchPipeline | None,
):
    """Use the explicit worker's deadline/fence; never construct another one.

    The compatibility path still performs its original archive operation, but
    does not silently create a model/quant source or claim those stages ran.
    """
    def not_run(reason):
        return {"status": "not_run", "reason_code": reason}

    if _cancelled(cancellation):
        stages = {key: not_run("collection_cancelled") for key in _RESEARCH_STAGES}
    elif research_pipeline is not None:
        output = parse_required_mapping(research_pipeline(), lambda: DraftAgentRecoveryError('research_pipeline_result_invalid', '研究补证流程没有返回可核验的分阶段结果'))
        stages = {
            key: deepcopy(dict(output[key]))
            if isinstance(output.get(key), Mapping)
            else not_run("research_pipeline_stage_missing")
            for key in _RESEARCH_STAGES
        }
    else:
        stages = {key: not_run("research_pipeline_not_configured") for key in _RESEARCH_STAGES}
        stages["research_archive"] = recover_research_documents(
            database, job_id=job_id, settings=settings, registry=registry,
            cancellation=cancellation, archive_collector=archive_collector,
        )

    archived = stages["research_archive"]
    enriched = stages["research_enrichment"]
    revisions = [dict(row) for row in enriched.get("revisions", []) if isinstance(row, Mapping)]
    refused = len(enriched.get("rejected") or [])
    # Auxiliary inputs are not snapshots or completed research findings. Their
    # own result/status stays in stages, not in these snapshot recovery counts.
    summary = {
        "attempted": int(archived.get("attempted") or 0) + len(revisions) + refused,
        "succeeded": int(archived.get("succeeded") or 0) + len(revisions),
        "failed": int(archived.get("failed") or 0) + refused,
        "persisted_snapshot_count": int(archived.get("persisted_snapshot_count") or 0) + len(revisions),
        "persisted_snapshots": [*parse_values(archived.get("persisted_snapshots")), *revisions],
    }
    return stages, summary


def _postfetch_observation_store(settings: Settings) -> ResearchDocumentStore | None:
    # A custom provider can omit the observation cache root.
    root = settings.workspace_root if type(settings) is Settings else getattr(settings, "workspace_root", None)
    if root is None:
        return None
    from pathlib import Path

    from research_system.market_data.research_archive import ResearchDocumentStore
    return ResearchDocumentStore(Path(root) / "cache" / "market_data_documents")


def _recover_with_scoped_providers(
    database: StrategyDatabase,
    *,
    job_id: str,
    registry: DimensionRegistry,
    collector: SnapshotCollector,
    max_workers: int,
    cancellation: Any | None,
) -> dict[str, Any]:
    scopes = _provider_gap_scopes(database, job_id=job_id, registry=registry)
    persisted: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for scope in scopes:
        if _cancelled(cancellation):
            break
        requested_types = list(scope["snapshot_types"])
        collector_types = list(requested_types)
        if (
            "market" not in collector_types
            and _BASIC_DEPENDENT_SNAPSHOT_TYPES.intersection(collector_types)
        ):
            collector_types.insert(0, "market")
        try:
            local_today = datetime.now(timezone.utc).astimezone(
                ZoneInfo(scope["exchange_timezone"])
            ).date()
            historical = scope["as_of_date"] != local_today
            rows = collector(
                query="数据中心 Agent 补采前置：按缺口重试 UZI 真实 provider",
                symbols=[scope["symbol"]],
                snapshot_types=collector_types,
                cache_root=None,
                research_profile="deep",
                max_workers=max(1, min(int(max_workers), 5)),
                uzi_root_route=False,
                no_resume=False,
                cancellation=cancellation,
                **(
                    {
                        "as_of_date": scope["as_of_date"],
                        "cutoff_at": cutoff_at_for_date(
                            scope["as_of_date"], scope["exchange_timezone"]
                        ),
                    }
                    if historical
                    else {}
                ),
            )
        except Exception as exc:  # noqa: BLE001 - one provider wave must not hide Agent fallback
            record_runtime_failure("market.recovery_wave", exc)
            failures.append(
                {
                    "symbol": scope["symbol"],
                    "dimensions": list(scope["dimensions"]),
                    "error_type": exc.__class__.__name__,
                }
            )
            continue
        by_type = {
            str(row.get("snapshot_type") or ""): dict(row)
            for row in rows
            if isinstance(row, Mapping)
        }
        now = datetime.now(timezone.utc)
        with database.session() as session:
            ingestion = SnapshotIngestionService(
                MarketDataRepository(session), registry=registry
            )
            adapter = UziSnapshotAdapter(registry=registry)
            for dimension, snapshot_type in zip(
                scope["dimensions"], requested_types, strict=True
            ):
                native = by_type.get(snapshot_type)
                if native is None:
                    failures.append(
                        {
                            "symbol": scope["symbol"],
                            "dimension": dimension,
                            "error_type": "collector_result_missing",
                        }
                    )
                    continue
                ingest = adapter.adapt(
                    native,
                    symbol=scope["symbol"],
                    market=scope["market"],
                    exchange_timezone=scope["exchange_timezone"],
                    as_of_date=scope["as_of_date"],
                    collection_task_id=scope["task_ids"].get(dimension),
                    provider_attempt_id=(
                        f"agent-provider-recovery:{job_id}:{now.isoformat()}"
                    ),
                )
                ingest.query_manifest["agent_recovery"] = {
                    "schema_version": "uzi-3.9.4-data-center-agent-recovery-v1",
                    "stage": "scoped_provider_retry",
                    "job_id": job_id,
                    "performed_at": now.isoformat(),
                }
                row = ingestion.ingest(ingest)
                persisted.append(
                    {
                        "symbol": scope["symbol"],
                        "dimension_id": dimension,
                        "snapshot_id": row.id,
                        "content_hash": row.content_hash,
                        "status": row.status,
                    }
                )
    return {
        "attempted_dimensions": sum(len(scope["dimensions"]) for scope in scopes),
        "persisted_snapshot_count": len(persisted),
        "persisted_snapshots": persisted,
        "failures": failures,
    }


def _provider_gap_scopes(
    database: StrategyDatabase,
    *,
    job_id: str,
    registry: DimensionRegistry,
) -> list[dict[str, Any]]:
    scopes: list[dict[str, Any]] = []
    with database.session() as session:
        job = session.get(MarketDataCollectionJob, job_id)
        if job is None:
            raise DraftAgentRecoveryError(
                "collection_job_not_found", "未找到采集任务"
            )
        tasks = list(
            session.scalars(
                select(MarketDataCollectionTask).where(
                    MarketDataCollectionTask.job_id == job.id
                )
            )
        )
        tasks_by_symbol: dict[str, list[MarketDataCollectionTask]] = {}
        for task in tasks:
            tasks_by_symbol.setdefault(task.symbol, []).append(task)
        repository = MarketDataRepository(session)
        resolver = SnapshotResolver(repository, registry=registry)
        for symbol, symbol_tasks in tasks_by_symbol.items():
            exemplar = symbol_tasks[0]
            current_local_date = datetime.now(timezone.utc).astimezone(
                ZoneInfo(exemplar.exchange_timezone)
            ).date()
            dates = sorted(
                {
                    task.start_date + timedelta(days=offset)
                    for task in symbol_tasks
                    for offset in range((task.end_date - task.start_date).days + 1)
                }
            )
            for as_of_date in dates:
                scoped_tasks = [
                    task
                    for task in symbol_tasks
                    if task.start_date <= as_of_date <= task.end_date
                    and (
                        as_of_date == current_local_date
                        or capability_for_dimension(task.dimension).can_reconstruct
                    )
                ]
                if not scoped_tasks:
                    continue
                coverage = resolver.coverage(
                    symbol=symbol,
                    market=exemplar.market,
                    as_of_date=as_of_date,
                    exchange_timezone=exemplar.exchange_timezone,
                )
                uzi_issue_dimensions = {
                    str(issue.get("dimension") or "")
                    for issue in parse_values(coverage.uzi_integrity.get("issues"))
                    if isinstance(issue, dict)
                    and str(issue.get("dimension") or "") != "overall"
                }
                requested_dimensions = {task.dimension for task in scoped_tasks}
                gap_dimensions = [
                    item.dimension
                    for item in coverage.dimensions
                    if item.dimension in requested_dimensions
                    and (
                        not item.eligible
                        or item.dimension in uzi_issue_dimensions
                        or any(
                            marker.endswith("_")
                            and item.dimension.startswith(marker)
                            for marker in uzi_issue_dimensions
                        )
                    )
                ]
                if not gap_dimensions:
                    continue
                task_ids = {task.dimension: task.id for task in scoped_tasks}
                scopes.append(
                    {
                        "symbol": symbol,
                        "market": exemplar.market,
                        "exchange_timezone": exemplar.exchange_timezone,
                        "as_of_date": as_of_date,
                        "dimensions": gap_dimensions,
                        "snapshot_types": [
                            registry.get(dimension).snapshot_type
                            for dimension in gap_dimensions
                        ],
                        "task_ids": task_ids,
                    }
                )
    return scopes


def select_draft_tasks(
    session: Session, job_id: str, requested_task_ids: Iterable[str] | None
) -> list[MarketDataCollectionTask]:
    job = session.get(MarketDataCollectionJob, job_id)
    if job is None:
        raise DraftAgentRecoveryError(
            "collection_job_not_found", "未找到采集任务"
        )
    query = select(MarketDataCollectionTask).where(MarketDataCollectionTask.job_id == job.id)
    if requested_task_ids is not None:
        if isinstance(requested_task_ids, (str, bytes)):
            raise DraftAgentRecoveryError("postfetch_task_scope_invalid", "补搜任务范围无效")
        requested_task_ids = frozenset(requested_task_ids)
        query = query.where(MarketDataCollectionTask.id.in_(requested_task_ids))
    tasks = list(session.scalars(query))
    if requested_task_ids is not None and {task.id for task in tasks} != requested_task_ids:
        raise DraftAgentRecoveryError("postfetch_task_scope_invalid", "补搜任务范围未获授权")
    return tasks


def load_coverage_snapshots(
    session: Session, dimensions: Iterable[DimensionCoverage]
) -> dict[str, MarketDataSnapshot]:
    rows: dict[str, MarketDataSnapshot] = {}
    for item in dimensions:
        if item.snapshot_id:
            row = session.get(MarketDataSnapshot, item.snapshot_id)
            if row is not None:
                rows[item.dimension] = row
    return rows


def load_draft_inputs(
    database: StrategyDatabase,
    *,
    job_id: str,
    registry: DimensionRegistry,
    requested_task_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    snapshots: list[dict[str, Any]] = []
    scopes: list[dict[str, Any]] = []
    skipped_historical_scopes: list[dict[str, Any]] = []
    task_ids: dict[tuple[str, str], str] = {}
    symbols: list[str] = []
    with database.session() as session:
        tasks = select_draft_tasks(session, job_id, requested_task_ids)
        repository = MarketDataRepository(session)
        resolver = SnapshotResolver(repository, registry=registry)
        seen_scopes: set[tuple[str, str, date]] = set()
        for task in tasks:
            task_ids[(task.symbol, task.dimension)] = task.id
            current_local_date = datetime.now(timezone.utc).astimezone(
                ZoneInfo(task.exchange_timezone)
            ).date()
            for offset in range((task.end_date - task.start_date).days + 1):
                as_of_date = task.start_date + timedelta(days=offset)
                scope_key = (task.symbol, task.market, as_of_date)
                if scope_key in seen_scopes:
                    continue
                seen_scopes.add(scope_key)
                scope = {
                    "symbol": task.symbol,
                    "market": task.market,
                    "exchange_timezone": task.exchange_timezone,
                    "as_of_date": as_of_date,
                }
                if as_of_date != current_local_date:
                    skipped_historical_scopes.append(
                        {**scope, "as_of_date": as_of_date.isoformat()}
                    )
                    continue
                if task.symbol not in symbols:
                    symbols.append(task.symbol)
                scopes.append(scope)
                coverage = resolver.coverage(
                    symbol=task.symbol,
                    market=task.market,
                    as_of_date=as_of_date,
                    exchange_timezone=task.exchange_timezone,
                )
                rows_by_dimension = load_coverage_snapshots(session, coverage.dimensions)
                for contract in registry:
                    if requested_task_ids is not None and contract.dimension != "0_basic" and not any(
                        selected.symbol == task.symbol and selected.dimension == contract.dimension
                        and selected.start_date <= as_of_date <= selected.end_date for selected in tasks
                    ):
                        continue
                    row = rows_by_dimension.get(contract.dimension)
                    snapshots.append(
                        project_native_snapshot(
                            row=row,
                            snapshot_type=contract.snapshot_type,
                            symbol=task.symbol,
                            as_of_date=as_of_date,
                            evidence=repository.list_snapshot_evidence(row.id) if row else [],
                            cutoff_at=cutoff_at_for_date(as_of_date, task.exchange_timezone),
                        )
                    )
    return {
        "snapshots": snapshots,
        "scopes": scopes,
        "skipped_historical_scopes": skipped_historical_scopes,
        "task_ids": task_ids,
        "symbols": symbols,
    }


def project_native_snapshot(
    *,
    row: MarketDataSnapshot | None,
    snapshot_type: str,
    symbol: str,
    as_of_date: date,
    evidence: Iterable[MarketDataEvidence] = (),
    cutoff_at: datetime | None = None,
) -> dict[str, Any]:
    if row is None:
        return {
            "snapshot_type": snapshot_type,
            "symbol": symbol,
            "snapshot_date": as_of_date.isoformat(),
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "quality_status": "data_gap",
            "facts": {
                "availability": "data_gap",
                "_uzi_raw_result": {
                    "ticker": symbol,
                    "data": {},
                    "source": "data_center_missing_snapshot",
                },
            },
            "source_trace": [],
        }
    payload = deepcopy(parse_record(row.payload_json))
    native_result = project_native_result(row)
    facts = deepcopy(cast(dict[str, object], native_result["data"]))
    facts["_uzi_raw_result"] = native_result
    facts["_market_data_input_snapshot"] = {"snapshot_id": row.id, "content_hash": row.content_hash}
    if isinstance(payload.get("_uzi_execution"), Mapping):
        facts["_uzi_execution"] = deepcopy(payload["_uzi_execution"])
    original_result = payload.get("_uzi_collector_original_result", payload.get("_uzi_raw_result"))
    if isinstance(original_result, dict):
        facts["_uzi_collector_original_result"] = deepcopy(original_result)
    facts.update(native_transport_facts(
        row, evidence=evidence,
        cutoff_at=cutoff_at or cutoff_at_for_date(as_of_date, row.exchange_timezone),
    ))
    facts["availability"] = (
        "available" if row.status == "available" else "data_gap"
    )
    query_manifest = parse_record(row.query_manifest_json)
    return {
        "snapshot_type": snapshot_type,
        "symbol": symbol,
        "snapshot_date": as_of_date.isoformat(),
        "retrieved_at": as_aware_utc(row.observed_at).isoformat(),
        "quality_status": query_manifest.get("native_quality_status")
        or ("available" if row.status == "available" else "data_gap"),
        "facts": facts,
        "source": {
            "provider_id": query_manifest.get("provider") or "uzi:draft",
            "chain_position": max(int(row.source_priority) - 10, 0),
        },
        "source_trace": parse_values(query_manifest.get("source_trace")),
        "degrade_reasons": parse_values(query_manifest.get("degrade_reasons")),
        "missing_fields": parse_values(query_manifest.get("missing_fields")),
    }


def persist_recovered_snapshots(
    database: StrategyDatabase,
    *,
    job_id: str,
    registry: DimensionRegistry,
    snapshots: list[dict[str, Any]],
    before_hashes: dict[tuple[str, str, str], str],
    task_ids: dict[tuple[str, str], str],
    allowed_scopes: list[dict[str, Any]],
    write_fence: Callable[[Session], bool] | None = None,
    cancellation: Cancellation | None = None,
    deadline_at: float | None = None,
    observation_store: ResearchDocumentStore | None = None,
    on_persist: Callable[[Session, str, MarketDataSnapshot], None] | None = None,
) -> list[dict[str, Any]]:
    scope_by_key = {
        (scope["symbol"], scope["as_of_date"]): scope for scope in allowed_scopes
    }
    now = datetime.now(timezone.utc)
    persisted: list[dict[str, Any]] = []
    with database.session() as session:
        repository = MarketDataRepository(session)
        ingestion = SnapshotIngestionService(
            repository, registry=registry
        )
        adapter = UziSnapshotAdapter(registry=registry)
        for snapshot in snapshots:
            if (cancellation is not None and cancellation.is_set()) or (
                deadline_at is not None and monotonic() >= deadline_at
            ) or (write_fence is not None and not write_fence(session)):
                raise DraftAgentRecoveryError("postfetch_worker_stopped", "补搜写入已取消、超时或租约失效")
            identity = snapshot_identity(snapshot)
            if canonical_hash(snapshot) == before_hashes.get(identity):
                continue
            symbol, snapshot_type, as_of_text = identity
            as_of_date = date.fromisoformat(as_of_text)
            scope = scope_by_key.get((symbol, as_of_date))
            if scope is None:
                continue
            dimension = adapter.dimension_for_snapshot_type(snapshot_type)
            task_id = task_ids.get((symbol, dimension))
            if task_id is None:
                continue
            recovered = deepcopy(snapshot)
            recovered["retrieved_at"] = now.isoformat()
            ingest = adapter.adapt(
                recovered,
                symbol=symbol,
                market=scope["market"],
                exchange_timezone=scope["exchange_timezone"],
                as_of_date=as_of_date,
                collection_task_id=task_id,
                provider_attempt_id=f"agent-recovery:{job_id}:{now.isoformat()}",
            )
            ingest.query_manifest["agent_recovery"] = {
                "schema_version": "uzi-3.9.4-data-center-agent-recovery-v1",
                "job_id": job_id,
                "performed_at": now.isoformat(),
            }
            preserve_recovery_input_provenance(repository, recovered, ingest)
            parse_postfetch_observations(recovered, ingest, dimension, observation_store)
            row = ingestion.ingest(ingest)
            if on_persist is not None:
                on_persist(session, task_id, row)
            persisted.append(
                {
                    "symbol": symbol,
                    "dimension_id": dimension,
                    "as_of_date": as_of_date.isoformat(),
                    "snapshot_id": row.id,
                    "content_hash": row.content_hash,
                    "status": row.status,
                }
            )
        if write_fence is not None and not write_fence(session):
            raise DraftAgentRecoveryError("postfetch_worker_stopped", "补搜写入租约失效")
    return persisted


def _parse_recovery_binding(facts: Mapping[str, object]) -> tuple[str, object] | None:
    binding = parse_optional_mapping(facts.get("_market_data_input_snapshot"))
    if binding is None:
        return None
    return str(binding.get("snapshot_id") or ""), binding.get("content_hash")


def preserve_recovery_input_provenance(
    repository: MarketDataRepository,
    recovered: Mapping[str, Any],
    ingest: SnapshotIngestInput,
) -> None:
    """Keep source observations separate from the projected working result."""
    facts = recovered.get("facts")
    if not facts or (binding := _parse_recovery_binding(facts)) is None:
        return
    snapshot_id, content_hash = binding
    original = repository.get_snapshot(snapshot_id)
    if original is None or original.content_hash != content_hash or (
        original.symbol, original.market, original.dimension, original.as_of_date
    ) != (ingest.symbol, ingest.market, ingest.dimension, ingest.as_of_date):
        raise DraftAgentRecoveryError("agent_recovery_input_mismatch", "Agent 补采输入的快照版本或范围已不一致")
    source = RecoverySource.from_db(original)
    source.preserve_source(ingest)
    evidence = repository.list_snapshot_evidence(original.id)
    transported = native_transport_facts(
        original, evidence=evidence,
        cutoff_at=cutoff_at_for_date(original.as_of_date, original.exchange_timezone),
    )
    source.preserve_evidence(ingest, facts, transported, evidence)


def _coverage_after_recovery(
    database: StrategyDatabase,
    *,
    registry: DimensionRegistry,
    scopes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    rows = []
    with database.session() as session:
        resolver = SnapshotResolver(MarketDataRepository(session), registry=registry)
        for scope in scopes:
            coverage = resolver.coverage(
                symbol=scope["symbol"],
                market=scope["market"],
                as_of_date=scope["as_of_date"],
                exchange_timezone=scope["exchange_timezone"],
            )
            rows.append(
                {
                    "symbol": scope["symbol"],
                    "as_of_date": scope["as_of_date"].isoformat(),
                    "report_ready": coverage.report_ready,
                    "report_generatable": coverage.report_generatable,
                    "quality": coverage.quality,
                    "gap_count": coverage.gap_count,
                    "missing_dimensions": [
                        item.dimension
                        for item in coverage.dimensions
                        if item.snapshot_id is None or not item.eligible
                    ],
                }
            )
    return rows


def snapshot_identity(snapshot: Mapping[str, object]) -> tuple[str, str, str]:
    return (
        str(snapshot.get("symbol") or "").strip().upper(),
        str(snapshot.get("snapshot_type") or "").strip(),
        str(snapshot.get("snapshot_date") or "").strip(),
    )


def _compact_stage(value: Any) -> dict[str, object]:
    stage = parse_record(value) if isinstance(value, dict) else {}
    return {
        key: stage.get(key)
        for key in (
            "schema_version",
            "enabled",
            "attempted",
            "succeeded",
            "failed",
            "critical_cleared",
            "exhausted",
            "exhausted_reason",
            "disabled_reason",
        )
        if key in stage
    }


def _cancelled(cancellation: Any | None) -> bool:
    # Injected cancellation objects may not have a check until execution.
    return cancellation.is_set() if isinstance(cancellation, Event) else bool(
        cancellation is not None
        and callable(getattr(cancellation, "is_set", None))
        and cancellation.is_set()
    )


__all__ = [
    "DraftAgentRecoveryError",
    "load_coverage_snapshots",
    "load_draft_inputs",
    "persist_recovered_snapshots",
    "preserve_recovery_input_provenance",
    "project_native_snapshot",
    "recover_collection_job_draft",
    "select_draft_tasks",
    "snapshot_identity",
]
