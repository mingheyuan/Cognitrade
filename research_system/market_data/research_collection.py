"""Persist research documents as a new data-centre snapshot revision."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock, local
from time import monotonic
from typing import Any, NotRequired, Protocol, TypedDict, Unpack, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import parse_record
from research_system.common.timeutil import as_aware_utc
from research_system.configuration.settings import Settings
from research_system.contracts.collection_jobs import CollectionJobRequest
from research_system.market_data.contracts import (
    CoverageResult,
    EvidenceInput,
    SeriesPointInput,
    SnapshotIngestInput,
    cutoff_at_for_date,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataEvidence,
    MarketDataSnapshot,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_archive import (
    ARCHIVE_VERSION,
    RESEARCH_SOURCES,
    ArchiveCandidate,
    ArchiveEvidenceError,
    ResearchArchiveCollector,
    ResearchDocumentStore,
    archive_error_details,
    research_subject_term,
)
from research_system.market_data.resolver import (
    SnapshotResolver,
    snapshot_pit_visibility_errors,
)
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.domain_packs.providers import Cancellation
from research_system.runtime.event_store import record_runtime_failure


class _SourceQuery(TypedDict):
    dimension: str
    symbol: str
    subject: str
    cutoff_at: datetime
    subject_terms: tuple[str, ...]
    cancellation: Cancellation
    requested_urls: NotRequired[list[str]]
    limit: NotRequired[int]


class _DocumentSource(Protocol):
    def collect(self, **query: Unpack[_SourceQuery]) -> Mapping[str, Any]: ...


class _ArchiveSettings(Protocol):
    @property
    def workspace_root(self) -> Path: ...


@dataclass(frozen=True)
class _ArchiveScope:
    task_id: str
    symbol: str
    market: str
    zone: str
    dimension: str
    as_of: date
    source_urls: list[str]

    def description(self) -> dict[str, str]:
        return {
            "symbol": self.symbol,
            "dimension": self.dimension,
            "as_of_date": self.as_of.isoformat(),
        }


def _parse_scope_ids(task_ids: Iterable[str]) -> frozenset[str]:
    try:
        if isinstance(task_ids, (str, bytes)):
            raise TypeError("invalid task IDs")
        keys = frozenset(task_ids)
        if any(not isinstance(key, str) or not key for key in keys):
            raise ValueError("invalid task IDs")
    except (TypeError, ValueError):
        raise ArchiveEvidenceError(
            "research_archive_task_scope_invalid", "归档任务范围未获授权"
        ) from None
    return keys


@dataclass(frozen=True)
class _ArchivePlan:
    scopes: list[_ArchiveScope]
    max_workers: int
    refresh_originals: bool

    @classmethod
    def from_db(
        cls, session: Session, job_id: str, task_ids: Iterable[str] | None
    ) -> _ArchivePlan | None:
        job = session.get(MarketDataCollectionJob, job_id)
        if job is None:
            raise ValueError("collection job not found")
        max_workers = min(5, max(1, int(job.max_concurrency)))
        request = CollectionJobRequest.from_db(job.request_json)
        refresh_originals = job.mode == "force_all" and job.origin == "manual"
        query = select(MarketDataCollectionTask).where(
            MarketDataCollectionTask.job_id == job_id
        )
        keys = None if task_ids is None else _parse_scope_ids(task_ids)
        if keys is not None:
            if not keys:
                return None
            query = query.where(MarketDataCollectionTask.id.in_(keys))
        tasks = list(session.scalars(query))
        if keys is not None and {task.id for task in tasks} != keys:
            raise ArchiveEvidenceError(
                "research_archive_task_scope_invalid", "归档任务范围未获授权"
            )

        # A mixed request may include structured gaps. Only its named documents
        # authorize acquisition when a URL list is present.
        by_dimension: dict[str, list[str]] = {}
        for link in request.research_document_requests:
            by_dimension.setdefault(link["dimension"], []).append(link["url"])
        scopes = [
            _ArchiveScope(
                task.id,
                task.symbol,
                task.market,
                task.exchange_timezone,
                task.dimension,
                task.start_date + timedelta(days=offset),
                list(by_dimension.get(task.dimension, ())),
            )
            for task in tasks
            if task.dimension in RESEARCH_SOURCES
            and (not by_dimension or task.dimension in by_dimension)
            for offset in range((task.end_date - task.start_date).days + 1)
        ]
        return cls(scopes, max_workers, refresh_originals)


@dataclass(frozen=True)
class _ArchiveCancellation:
    deadline: float
    parent: Cancellation | None

    def is_set(self) -> bool:
        return monotonic() >= self.deadline or (
            self.parent is not None and self.parent.is_set()
        )


class _WorkerCollector(local):
    # A transport belongs to its worker thread; external collectors remain shared.
    collector: ResearchArchiveCollector | None = None


def _document_store(settings: _ArchiveSettings) -> ResearchDocumentStore:
    return ResearchDocumentStore(
        Path(settings.workspace_root) / "cache" / "market_data_documents"
    )


_Original = tuple[EvidenceInput, str, str]
_SnapshotKey = dict[str, str]


@dataclass(frozen=True)
class _ArchiveRefresh:
    originals: list[_Original]
    inputs: list[_SnapshotKey]
    observed_at: datetime


def _find_originals(
    repository: MarketDataRepository,
    scope: _ArchiveScope,
    snapshot: MarketDataSnapshot,
    existing: list[MarketDataEvidence],
    has_documents: bool,
) -> _ArchiveRefresh | None:
    # A structured refresh may have replaced the raw snapshot without carrying
    # its documents. Search only this security, day and dimension.
    owner = snapshot
    if not has_documents:
        cutoff = cutoff_at_for_date(scope.as_of, scope.zone)
        for prior in repository.list_snapshots(
            symbol=scope.symbol,
            market=scope.market,
            dimension=scope.dimension,
            as_of_date=scope.as_of,
            cutoff_at=cutoff,
            limit=100,
        ):
            if snapshot_pit_visibility_errors(repository, prior, cutoff):
                continue
            proofs = repository.list_snapshot_evidence(prior.id)
            if research_document_inventory(proofs)["document_count"]:
                owner = prior
                existing = [
                    row for row in proofs if row.source_kind == "research_document"
                ]
                break
    originals = [(_parse_evidence_input(row), row.id, owner.id) for row in existing]
    if not originals:
        return None
    inputs = [
        {"snapshot_id": row.id, "content_hash": row.content_hash}
        for row in {snapshot.id: snapshot, owner.id: owner}.values()
    ]
    # Retain both observation times. An old document must not backdate new raw data.
    observed_at = max(
        as_aware_utc(snapshot.observed_at),
        as_aware_utc(owner.observed_at),
        *(row.observed_at for row, _, _ in originals),
    )
    return _ArchiveRefresh(originals, inputs, observed_at)


def _selected_snapshot(
    repository: MarketDataRepository, coverage: CoverageResult, dimension: str
) -> MarketDataSnapshot | None:
    chosen = next(
        (row for row in coverage.dimensions if row.dimension == dimension), None
    )
    if chosen and chosen.snapshot_id:
        return repository.get_snapshot(chosen.snapshot_id)
    return None


def _parse_subject_data(row: MarketDataSnapshot | None) -> Mapping[str, object]:
    if row is None:
        return {}
    return dict(row.payload_json.get("raw") or row.payload_json)


@dataclass(frozen=True)
class _ArchiveInputs:
    snapshot_id: str
    subject: str
    terms: tuple[str, ...]
    context: list[_SnapshotKey]
    refresh: _ArchiveRefresh | None

    @classmethod
    def from_db(
        cls,
        repository: MarketDataRepository,
        coverage: CoverageResult,
        snapshot: MarketDataSnapshot,
        symbol: str,
        refresh: _ArchiveRefresh | None,
    ) -> _ArchiveInputs:
        # Context must use the published facts chosen at the requested cutoff.
        raw = parse_record(snapshot.payload_json.get("raw"))
        basic = _selected_snapshot(repository, coverage, "0_basic")
        basic_raw = _parse_subject_data(basic)
        subject = next(
            (
                term
                for value in (
                    raw.get("industry"),
                    basic_raw.get("industry"),
                    raw.get("name"),
                    basic_raw.get("name"),
                )
                if (term := research_subject_term(value)) is not None
            ),
            symbol,
        )
        industry = _selected_snapshot(repository, coverage, "7_industry")
        industry_raw = _parse_subject_data(industry)
        terms = tuple(
            dict.fromkeys(
                term
                for context in (raw, basic_raw, industry_raw)
                for key in (
                    "name",
                    "industry",
                    "industry_name",
                    "sw_level1",
                    "sw_level2",
                )
                if (term := research_subject_term(context.get(key))) is not None
            )
        )
        rows = [row for row in (snapshot, basic, industry) if row is not None]
        context = [
            {"snapshot_id": row.id, "content_hash": row.content_hash} for row in rows
        ]
        if refresh is not None:
            refresh = _ArchiveRefresh(
                refresh.originals,
                list(
                    {
                        row["snapshot_id"]: row for row in [*refresh.inputs, *context]
                    }.values()
                ),
                max(
                    refresh.observed_at,
                    *(as_aware_utc(row.observed_at) for row in rows),
                ),
            )
        return cls(snapshot.id, subject, terms, context, refresh)


@dataclass
class _ArchiveRun:
    database: StrategyDatabase
    job_id: str
    settings: _ArchiveSettings
    registry: DimensionRegistry
    cancellation: _ArchiveCancellation
    archive_collector: _DocumentSource | None
    progress_callback: Callable[[dict[str, object]], None] | None
    plan: _ArchivePlan
    transports: _WorkerCollector = field(init=False, default_factory=_WorkerCollector)
    attempts: list[dict[str, object]] = field(init=False, default_factory=list)
    persisted: list[dict[str, str]] = field(init=False, default_factory=list)
    progress_lock: Lock = field(init=False, default_factory=Lock)

    def collector(self) -> _DocumentSource:
        if self.archive_collector is not None:
            return self.archive_collector
        if self.transports.collector is None:
            from research_system.adapters.vendors.uzi_browser_adapter import (
                UziBrowserAdapter,
            )

            settings = self.settings
            store = _document_store(settings)
            # External configurations can omit the browser integration entirely.
            browser_enabled = (
                settings.browser_sources_enabled
                if type(settings) is Settings
                else getattr(settings, "browser_sources_enabled", False)
            )
            self.transports.collector = ResearchArchiveCollector(
                store=store,
                browser_adapter=UziBrowserAdapter(cast(Settings, settings))
                if browser_enabled
                else None,
            )
        return self.transports.collector

    def progress(self, active: dict[str, str] | None) -> None:
        if self.progress_callback is not None:
            with self.progress_lock:
                self.progress_callback(
                    {
                        "total": len(self.plan.scopes),
                        "completed": len(self.attempts),
                        "active": active,
                        "attempts": list(self.attempts),
                        "persisted_snapshot_count": len(self.persisted),
                        "max_concurrency": self.plan.max_workers,
                    }
                )

    def read_inputs(self, scope: _ArchiveScope) -> _ArchiveInputs | None:
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            coverage = SnapshotResolver(repository, registry=self.registry).coverage(
                scope.symbol, scope.market, scope.as_of, exchange_timezone=scope.zone
            )
            snapshot = _selected_snapshot(repository, coverage, scope.dimension)
            if snapshot is None:
                self.attempts.append(
                    {
                        "symbol": scope.symbol,
                        "dimension": scope.dimension,
                        "status": "input_missing",
                        "reason": "collect_dimension_before_research",
                    }
                )
                self.progress(None)
                return None
            existing = [
                row
                for row in repository.list_snapshot_evidence(snapshot.id)
                if row.source_kind == "research_document"
            ]
            inventory = research_document_inventory(existing)
            has_documents = bool(inventory["document_count"])
            if (
                has_documents
                and not self.plan.refresh_originals
                and not scope.source_urls
            ):
                self.attempts.append(
                    {
                        "symbol": scope.symbol,
                        "dimension": scope.dimension,
                        "status": "ready",
                        "reused": True,
                        "document_inventory": inventory,
                        "research_completion": "not_assessed",
                        "raw_enrichment": "not_run",
                    }
                )
                self.progress(None)
                return None
            refresh = None
            if self.plan.refresh_originals and not scope.source_urls:
                refresh = _find_originals(
                    repository, scope, snapshot, existing, has_documents
                )
            return _ArchiveInputs.from_db(
                repository, coverage, snapshot, scope.symbol, refresh
            )

    def acquire_documents(
        self, scope: _ArchiveScope, inputs: _ArchiveInputs, cutoff: datetime
    ) -> Mapping[str, Any]:
        if inputs.refresh is not None:
            return _reextract_archived_originals(
                inputs.refresh.originals,
                store=_document_store(self.settings),
                dimension=scope.dimension,
                symbol=scope.symbol,
                subject=inputs.subject,
                subject_terms=inputs.terms,
                cutoff_at=cutoff,
                cancellation=self.cancellation,
                deadline=self.cancellation.deadline,
            )
        query: _SourceQuery = {
            "dimension": scope.dimension,
            "symbol": scope.symbol,
            "subject": inputs.subject,
            "cutoff_at": cutoff,
            "subject_terms": inputs.terms,
            "cancellation": self.cancellation,
        }
        if scope.source_urls:
            query["requested_urls"] = scope.source_urls
            query["limit"] = len(scope.source_urls)
        return self.collector().collect(**query)

    def persist_documents(
        self,
        scope: _ArchiveScope,
        inputs: _ArchiveInputs,
        cutoff: datetime,
        evidence: list[EvidenceInput],
        attempt: dict[str, object],
    ) -> None:
        for document in evidence:
            document.metadata = {
                **document.metadata,
                "subject_context_snapshots": inputs.context,
            }
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            if self.cancellation.is_set():
                raise ArchiveEvidenceError(
                    "archive_cancelled_or_deadline", "原文提取已取消或达到时限"
                )
            refresh = inputs.refresh
            if refresh is not None:
                _validate_refresh_inputs(
                    repository, refresh.inputs, cutoff, refresh.originals
                )
            row = persist_research_documents(
                repository,
                registry=self.registry,
                snapshot_id=inputs.snapshot_id,
                documents=evidence,
                collection_task_id=scope.task_id,
                job_id=self.job_id,
                observed_at=refresh.observed_at if refresh is not None else None,
            )
            reused = row.id == inputs.snapshot_id
            attempt["reused"] = reused
            if not reused:
                self.persisted.append(
                    {
                        "symbol": scope.symbol,
                        "dimension_id": scope.dimension,
                        "as_of_date": scope.as_of.isoformat(),
                        "snapshot_id": row.id,
                        "content_hash": row.content_hash,
                        "status": row.status,
                    }
                )

    def collect_scope(self, scope: _ArchiveScope) -> None:
        if self.cancellation.is_set():
            self.attempts.append(
                {
                    **scope.description(),
                    "status": "cancelled",
                    "reason": "research_archive_deadline"
                    if monotonic() >= self.cancellation.deadline
                    else "collection_cancelled",
                }
            )
            return
        self.progress(scope.description())
        inputs = self.read_inputs(scope)
        if inputs is None:
            return
        cutoff = cutoff_at_for_date(scope.as_of, scope.zone)
        try:
            result = self.acquire_documents(scope, inputs, cutoff)
            attempt: dict[str, object] = {
                **scope.description(),
                "status": result["status"],
                "sources": result["attempts"],
                "document_inventory": result.get("document_inventory"),
                "research_completion": "not_assessed",
                "raw_enrichment": "not_run",
                "subject_context": inputs.context,
            }
            if inputs.refresh is not None:
                attempt["acquisition_mode"] = "archived_original_reextraction"
                attempt["inputs"] = inputs.refresh.inputs
            if result["evidence"]:
                self.persist_documents(
                    scope, inputs, cutoff, result["evidence"], attempt
                )
        except Exception as exc:  # noqa: BLE001 - other source scopes remain independently recoverable
            record_runtime_failure("research.collect_scope", exc)
            attempt = {
                "symbol": scope.symbol,
                "dimension": scope.dimension,
                "status": "failed",
                **archive_error_details(exc),
                "retryable": True,
            }
        self.attempts.append(attempt)
        self.progress(None)

    def collect_requested_scopes(self) -> dict[str, object]:
        # Drain active bounded requests on cancellation; queued scopes check the deadline first.
        with ThreadPoolExecutor(
            max_workers=self.plan.max_workers, thread_name_prefix="research-archive"
        ) as pool:
            list(pool.map(self.collect_scope, self.plan.scopes))
        self.progress(None)
        succeeded = sum(row["status"] == "ready" for row in self.attempts)
        return {
            "enabled": True,
            "attempted": len(self.attempts),
            "succeeded": succeeded,
            "failed": len(self.attempts) - succeeded,
            "persisted_snapshot_count": len(self.persisted),
            "persisted_snapshots": self.persisted,
            "attempts": self.attempts,
            "deadline_exceeded": monotonic() >= self.cancellation.deadline,
            "max_concurrency": self.plan.max_workers,
            "document_inventory_ready": bool(self.plan.scopes)
            and succeeded == len(self.attempts),
            "research_completion": "not_assessed",
            "raw_enrichment": "not_run",
            # The archive inventory does not establish per-finding evidence.
            "evidence_check_passed": None,
            "evidence_check_scope": "document_inventory_only",
        }


def recover_research_documents(
    database: StrategyDatabase,
    *,
    job_id: str,
    settings: _ArchiveSettings,
    registry: DimensionRegistry,
    cancellation: Cancellation | None = None,
    archive_collector: _DocumentSource | None = None,
    progress_callback: Callable[[dict[str, object]], None] | None = None,
    max_duration_seconds: float = 600,
    task_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Collect only explicitly authorized tasks; a direct call may select the whole job."""
    deadline = monotonic() + max(0.0, max_duration_seconds)
    with database.session() as session:
        plan = _ArchivePlan.from_db(session, job_id, task_ids)
    if plan is None:
        return {
            "status": "not_requested",
            "reason_code": "research_archive_task_scope_empty",
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "persisted_snapshot_count": 0,
            "persisted_snapshots": [],
            "attempts": [],
            "document_inventory_ready": False,
            "research_completion": "not_assessed",
            "raw_enrichment": "not_run",
            "evidence_check_passed": None,
        }
    return _ArchiveRun(
        database,
        job_id,
        settings,
        registry,
        _ArchiveCancellation(deadline, cancellation),
        archive_collector,
        progress_callback,
        plan,
    ).collect_requested_scopes()


def research_document_inventory(
    evidence: Iterable[MarketDataEvidence | EvidenceInput],
) -> dict[str, Any]:
    """Count original documents, not URLs or Agent findings.

    One archived original can support multiple distinct findings. The future
    explicit enrichment stage binds those findings by document hash + excerpt;
    it must not manufacture another copy of the document to pass a URL count.
    """
    hashes = {
        item.content_hash
        for item in evidence
        if item.source_kind == "research_document"
        and item.inline_content
        and item.content_ref
        and item.source_url
        and item.content_hash
    }
    return {
        "status": "available" if hashes else "missing",
        "document_count": len(hashes),
        "content_hashes": sorted(hashes),
    }


def research_archive_gap_dimensions(
    repository: MarketDataRepository,
    *,
    registry: DimensionRegistry,
    symbol: str,
    market: str,
    as_of_date: date,
    dimensions: Iterable[str],
) -> list[str]:
    """Find unarchived research scopes without reading remote sources."""
    coverage = SnapshotResolver(repository, registry=registry).coverage(
        symbol, market, as_of_date
    )
    by_dim = {row.dimension: row for row in coverage.dimensions}
    missing = []
    for dimension in dimensions:
        if dimension not in RESEARCH_SOURCES:
            continue
        row = by_dim.get(dimension)
        evidence = (
            repository.list_snapshot_evidence(row.snapshot_id)
            if row and row.snapshot_id
            else []
        )
        if not research_document_inventory(evidence)["document_count"]:
            missing.append(dimension)
    return missing


def _parse_evidence_input(row: MarketDataEvidence) -> EvidenceInput:
    return EvidenceInput.model_validate(
        {
            "provider": row.provider,
            "source_url": row.source_url,
            "source_kind": row.source_kind,
            "title": row.title,
            "mime_type": row.mime_type,
            "content_hash": row.content_hash,
            "content_ref": row.content_ref,
            "inline_content": row.inline_content,
            "published_at": as_aware_utc(row.published_at),
            "observed_at": as_aware_utc(row.observed_at),
            "grade": row.grade,
            "immutable_proof": row.immutable_proof,
            "is_manual": row.is_manual,
            "metadata": deepcopy(row.metadata_json or {}),
        }
    )


class _ArchivedOriginalTransport:
    """Replay one already verified local response through the existing parser.

    This has no network client, discovery method, redirect, or URL fallback.
    Reusing the collector's parser avoids a second PDF/HTML extraction policy.
    """

    status_code = 200

    def __init__(self, url: str, content: bytes) -> None:
        self.url, self.content = url, content

    def get(self, url: str, **kwargs: object) -> _ArchivedOriginalTransport:
        if url != self.url:
            raise ArchiveEvidenceError(
                "archive_replay_url_mismatch", "原件引用地址不匹配"
            )
        return self

    def raise_for_status(self) -> None:
        pass

    def close(self) -> None:
        pass

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset : offset + chunk_size]


def _verified_original_content(original: EvidenceInput) -> bytes:
    path = Path(str(original.content_ref or ""))
    if (
        not path.is_absolute()
        or path.stem != original.content_hash
        or path.parent.name != original.content_hash[:2]
    ):
        raise ArchiveEvidenceError(
            "archive_original_path_invalid", "原件引用不是按内容 hash 归档的路径"
        )
    try:
        if path.stat().st_size > 12 * 1024 * 1024:
            raise ArchiveEvidenceError(
                "archive_document_too_large", "原文超过归档大小限制"
            )
        content = path.read_bytes()
    except OSError:
        raise ArchiveEvidenceError(
            "archive_original_unavailable", "本地归档原件不可读，未重新联网抓取"
        ) from None
    if sha256(content).hexdigest() != original.content_hash:
        raise ArchiveEvidenceError(
            "archive_content_corrupt", "已归档文档内容 hash 不匹配"
        )
    return content


def _parse_original_candidate(original: EvidenceInput) -> ArchiveCandidate:
    # The archive reader enforces the same URL policy for stored and live candidates.
    metadata = original.metadata
    return ArchiveCandidate(
        url=cast(str, original.source_url),
        title=original.title or "",
        published_at=original.published_at,
        publisher_document_id=metadata.get("publisher_document_id"),
        listing_url=metadata.get("listing_url"),
        listing_hash=metadata.get("listing_hash"),
        immutable_attachment=bool(
            metadata.get("publisher_document_id") and metadata.get("listing_hash")
        ),
        attachment_proof_basis=metadata.get("proof_basis"),
        security_code=(metadata.get("relevance") or {}).get("security_code"),
    )


def _reextract_archived_originals(
    originals: list[_Original],
    *,
    store: ResearchDocumentStore,
    dimension: str,
    symbol: str,
    subject: str,
    subject_terms: tuple[str, ...],
    cutoff_at: datetime,
    cancellation: Cancellation,
    deadline: float,
) -> dict[str, object]:
    documents: list[EvidenceInput] = []
    attempts: list[dict[str, object]] = []
    seen: set[str | None] = set()
    for original, evidence_id, snapshot_id in originals:
        if cancellation.is_set() or monotonic() >= deadline:
            raise ArchiveEvidenceError(
                "archive_cancelled_or_deadline", "原文提取已取消或达到时限"
            )
        if original.content_hash in seen:
            continue
        seen.add(original.content_hash)
        if original.grade.value not in {"A", "B"} or not original.immutable_proof:
            raise ArchiveEvidenceError(
                "archive_original_proof_invalid", "原件缺少已验证的不可变来源依据"
            )
        content = _verified_original_content(original)
        candidate = _parse_original_candidate(original)
        parsed = ResearchArchiveCollector(
            store=store,
            http=_ArchivedOriginalTransport(candidate.url, content),
            # Replay its proven observation; the new extraction time below is
            # separate and must not be presented as a new source retrieval.
            clock=lambda observed=original.observed_at: observed,
        ).archive(
            candidate,
            dimension=dimension,
            symbol=symbol,
            subject=subject,
            subject_terms=subject_terms,
            cutoff_at=cutoff_at,
            cancellation=cancellation,
            deadline=deadline,
        )
        document = original.model_copy(deep=True)
        document.inline_content = parsed.inline_content
        document.metadata = {
            **document.metadata,
            "archive_version": ARCHIVE_VERSION,
            "text_extraction": parsed.metadata["text_extraction"],
            "text_reextraction": {
                "source_evidence_id": evidence_id,
                "source_snapshot_id": snapshot_id,
                "source_content_hash": original.content_hash,
                "source_observed_at": original.observed_at.isoformat(),
                "extracted_at": datetime.now(UTC).isoformat(),
                "transport": "verified_local_original",
                "network_requests": 0,
            },
        }
        documents.append(document)
        attempts.append(
            {
                "stage": "local_original_reextraction",
                "status": "extracted",
                "content_hash": document.content_hash,
                "source_evidence_id": evidence_id,
                "text_content_hash": document.metadata["text_extraction"][
                    "text_content_hash"
                ],
            }
        )
    return {
        "status": "ready",
        "evidence": documents,
        "attempts": attempts,
        "document_inventory": research_document_inventory(documents),
    }


def _validate_refresh_inputs(
    repository: MarketDataRepository,
    inputs: list[_SnapshotKey],
    cutoff: datetime,
    originals: list[_Original],
) -> None:
    """Recheck current raw and original owners immediately before new writes."""
    locked = {
        row.id: row
        for row in repository.lock_snapshots_for_update(
            row["snapshot_id"] for row in inputs
        )
    }
    for identity in inputs:
        row = locked.get(identity["snapshot_id"])
        if (
            row is None
            or row.revoked_at is not None
            or row.content_hash != identity["content_hash"]
            or snapshot_pit_visibility_errors(repository, row, cutoff)
        ):
            raise ArchiveEvidenceError(
                "archive_refresh_input_changed",
                "重提取依赖已变更、撤销或不满足历史时点",
            )
    for original, evidence_id, snapshot_id in originals:
        proof = next(
            (
                row
                for row in repository.list_snapshot_evidence(snapshot_id)
                if row.id == evidence_id
            ),
            None,
        )
        if (
            proof is None
            or _parse_evidence_input(proof).model_dump() != original.model_dump()
        ):
            raise ArchiveEvidenceError(
                "archive_refresh_input_changed", "重提取原件证据已变更或不再绑定"
            )
        _verified_original_content(original)


def _validate_documents(documents: list[EvidenceInput], cutoff: datetime) -> None:
    for document in documents:
        if (
            document.source_kind != "research_document"
            or not document.inline_content
            or not document.content_ref
        ):
            raise ValueError(
                "research evidence requires persisted original content and excerpt"
            )
        if document.published_at > cutoff:
            raise ValueError("research evidence crosses snapshot cutoff")
        if document.observed_at > cutoff and (
            document.grade.value != "B" or not document.immutable_proof
        ):
            raise ValueError(
                "historical research evidence requires archive version proof"
            )


def _fresh_documents(
    evidence: list[EvidenceInput],
    existing_hashes: set[str],
    documents: list[EvidenceInput],
) -> list[EvidenceInput]:
    # A re-extraction of the same immutable PDF is a NEW evidence version.
    # Legacy duplicates retain the old source-hash behavior; explicit text
    # versions include their extraction/content identity, not local paths.
    existing_keys = {
        row.evidence_key() for row in evidence if row.source_kind == "research_document"
    }
    return list(
        {
            row.evidence_key(): row
            for row in documents
            if (
                row.evidence_key() not in existing_keys
                if row.metadata.get("text_extraction") is not None
                else row.content_hash not in existing_hashes
            )
        }.values()
    )


def _parse_archive_manifest(
    original: MarketDataSnapshot,
    job_id: str,
    evidence: list[EvidenceInput],
    existing_hashes: set[str],
    fresh: list[EvidenceInput],
) -> dict[str, object]:
    manifest = deepcopy(original.query_manifest_json or {})
    manifest["research_archive"] = {
        "version": ARCHIVE_VERSION,
        "job_id": job_id,
        "documents": sorted({*existing_hashes, *(row.content_hash for row in fresh)}),
        "evidence_modes": sorted(
            {str(row.metadata.get("evidence_mode") or "unknown") for row in fresh}
        ),
        "document_inventory": "available",
        "research_completion": "not_assessed",
        "raw_enrichment": "not_run",
    }
    text_extractions = [
        {
            "evidence_key": row.evidence_key(),
            "binding": deepcopy(row.metadata["text_extraction"]),
        }
        for row in [*evidence, *fresh]
        if row.metadata.get("text_extraction") is not None
    ]
    if text_extractions:
        manifest["research_archive"]["text_extractions"] = sorted(
            text_extractions, key=lambda row: row["evidence_key"]
        )
    return manifest


def persist_research_documents(
    repository: MarketDataRepository,
    *,
    registry: DimensionRegistry,
    snapshot_id: str,
    documents: list[EvidenceInput],
    collection_task_id: str,
    job_id: str,
    now: datetime | None = None,
    observed_at: datetime | None = None,
) -> MarketDataSnapshot:
    original = repository.require_snapshot(snapshot_id)
    cutoff = cutoff_at_for_date(original.as_of_date, original.exchange_timezone)
    _validate_documents(documents, cutoff)
    existing = repository.list_snapshot_evidence(original.id)
    evidence = [_parse_evidence_input(row) for row in existing]
    existing_hashes = {
        row.content_hash for row in existing if row.source_kind == "research_document"
    }
    fresh = _fresh_documents(evidence, existing_hashes, documents)
    if not fresh:
        return original
    manifest = _parse_archive_manifest(
        original, job_id, evidence, existing_hashes, fresh
    )
    now = now or datetime.now(UTC)
    if observed_at is not None:
        # Offline re-extraction can retain source observation time, never
        # precede the current raw snapshot or any newly bound proof.
        observed_at = max(
            observed_at,
            as_aware_utc(original.observed_at),
            *(row.observed_at for row in [*evidence, *fresh]),
        )
    if now > cutoff:
        manifest["pit_mode"] = "historical_reconstruction"
    ingest = SnapshotIngestInput.model_validate(
        {
            "symbol": original.symbol,
            "market": original.market,
            "exchange_timezone": original.exchange_timezone,
            "dimension": original.dimension,
            "contract_version": original.contract_version,
            "as_of_date": original.as_of_date,
            "status": original.status,
            "payload": deepcopy(original.payload_json),
            "effective_at": as_aware_utc(original.effective_at),
            "published_at": as_aware_utc(original.published_at),
            "observed_at": observed_at or now,
            "ingested_at": now,
            "source_version": original.source_version,
            "source_priority": original.source_priority,
            "origin": "derived",
            "query_manifest": manifest,
            "validation": deepcopy(original.validation_json),
            "field_sources": deepcopy(original.field_sources_json),
            "evidence": [*evidence, *fresh],
            "collection_task_id": collection_task_id,
            "provider_attempt_id": f"research-archive:{job_id}:{now.isoformat()}",
            "series_points": [
                SeriesPointInput(
                    series_key=row.series_key,
                    point_at=as_aware_utc(row.point_at),
                    effective_at=as_aware_utc(row.effective_at),
                    published_at=as_aware_utc(row.published_at),
                    observed_at=as_aware_utc(row.observed_at),
                    value=row.value_json,
                    source_version=row.source_version,
                    metadata=row.metadata_json,
                )
                for row in repository.list_snapshot_series_points(original.id)
            ],
        }
    )
    return SnapshotIngestionService(repository, registry=registry).ingest(ingest)
