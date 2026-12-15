from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime
from inspect import Parameter, signature
from threading import Event, RLock, Thread
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from research_system.common.timeutil import utc_now
from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
)
from research_system.market_data import (
    fund_collection_jobs,
    fund_collection_leases,
    fund_collection_publication,
)
from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundleMaterializer,
    BundlePublisher,
    IncompleteBundleError,
)
from research_system.market_data.collection import (
    DEFAULT_COLLECTION_CONCURRENCY,
    EQUITY_COLLECTION_JOB_TYPES,
    MAX_COLLECTION_CONCURRENCY,
    MIN_COLLECTION_CONCURRENCY,
    CollectionJobError,
    MarketDataCollectionCoordinator,
    iso,
    market_scope,
)
from research_system.market_data.collection_controls import parse_retry_scope
from research_system.market_data.collection_reuse import profile_dependencies_pending
from research_system.market_data.collection_store import CollectionStore
from research_system.market_data.contracts import (
    CollectionStatus,
    canonical_hash,
    require_aware_utc,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_controls import (
    enqueue_fund_retry,
    enqueue_recovery,
    request_fund_cancellation,
    select_fund_retry,
)
from research_system.market_data.fund_collection_jobs import (
    FUND_EXCHANGE_TIMEZONE,
    FUND_HOLDING_JOB_TYPE,
    FUND_MARKET,
    FundChildRun,
    FundClaim,
    FundExpansionFailure,
    create_or_replay_fund,
    parse_fund_launch,
)
from research_system.market_data.fund_collection_leases import (
    CancellationView,
    FundExpansionCancelled,
    FundExpansionLeaseLost,
)
from research_system.market_data.fund_collection_recovery import FundCollectionRecovery
from research_system.market_data.fund_collection_results import FundCollectionResults
from research_system.market_data.fund_collection_resume import select_pending
from research_system.market_data.fund_collection_snapshots import (
    FundCollectionSnapshots,
)
from research_system.market_data.job_diagnostics import (
    fund_gap_dimensions,
    project_fund_parent_status,
    summarize_fund_portfolio,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataSnapshot,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_collection import (
    research_archive_gap_dimensions,
)
from research_system.market_data.resolver import SnapshotResolver
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.domain_packs.finance import finance
from research_system.runtime.event_store import record_runtime_failure, trace_collection

FundSnapshotLoader = Callable[..., Mapping[str, Any]]
Clock = Callable[[], datetime]
bundle_proposal_requires_degraded_ack = fund_collection_publication.bundle_proposal_requires_degraded_ack


def parse_subscription_candidate(job: MarketDataCollectionJob) -> Mapping[str, Any] | None:
    candidate: Mapping[str, Any] | None = dict(job.checkpoint_json or {}).get("publication_candidate")
    return candidate


class FundHoldingCollectionCoordinator:
    """Expand one persisted fund holding slot into ordinary equity collection jobs.

    The parent owns exactly one ``fund_top_holdings`` task and one ``CN_FUND``
    bundle.  Its ten holdings are then grouped by their still-missing equity
    dimensions and passed to the existing equity coordinator.  Historical
    execution may reconstruct the parent only through dated official reports
    published by the requested cutoff; current-state fund pages are never
    backdated.
    """

    def __init__(
        self,
        database: StrategyDatabase,
        *,
        equity_collection: MarketDataCollectionCoordinator | None = None,
        fund_snapshot_loader: FundSnapshotLoader | Any | None = None,
        adapter: Any | None = None,
        registry: DimensionRegistry | None = None,
        max_background_jobs: int = 1,
        clock: Clock | None = None,
    ) -> None:
        if registry is None:
            from research_system.market_data.fund_holdings_contracts import (
                FUND_TOP_HOLDINGS_REGISTRY,
            )

            registry = FUND_TOP_HOLDINGS_REGISTRY
        if adapter is None:
            from research_system.market_data.fund_holdings_adapter import (
                FundTopHoldingsSnapshotAdapter,
            )

            adapter = FundTopHoldingsSnapshotAdapter(registry=registry)
        self.database = database
        self.store = CollectionStore(database)
        self.registry = registry
        self.adapter = adapter
        self.fund_snapshot_loader = fund_snapshot_loader
        self._owns_equity_collection = equity_collection is None
        self.equity_collection = equity_collection or MarketDataCollectionCoordinator(
            database
        )
        self._clock = clock or utc_now
        self.leases = fund_collection_leases.FundCollectionLeases(database, self._collection_time)
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_background_jobs)),
            thread_name_prefix="fund-holding-job",
        )
        self._futures: dict[str, Future[None]] = {}
        self._recovery_futures: dict[str, Future[None]] = {}
        self._cancellations: dict[str, Event] = {}
        self._lock = RLock()
        self.publication = fund_collection_publication.FundCollectionPublication(
            database, registry, self.equity_collection, self._lock, self._collection_time,
        )
        self.results = FundCollectionResults(
            database, self._lock, self._collection_time, self._local_today, self.publication,
        )
        self.snapshots = FundCollectionSnapshots(
            database, registry, self.leases, self.results, self._collection_time, self._local_today,
            self._collect_current_fund_snapshot, self._collect_historical_fund_snapshot,
        )
        self.recovery = FundCollectionRecovery(
            database, self.equity_collection, self.publication, self._collection_time, self._local_today,
            self._missing_equity_dimensions, self._resume_equity_agent_children,
        )

    def create_job(
        self,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        fund_code: str | None = None,
        as_of_date: date | None = None,
        symbols: Iterable[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        dimensions: Iterable[str] | str | None = None,
        equity_dimensions: Iterable[str] | str = "all",
        mode: str = "missing_or_stale",
        max_concurrency: int = DEFAULT_COLLECTION_CONCURRENCY,
        publish_when_complete: bool = False,
        idempotency_key: str | None = None,
        investment_cycle: str = "long_term",
        origin: str = "manual",
        subscription_id: str | None = None,
        subscription_claim_until: datetime | None = None,
        submit: bool = True,
    ) -> dict[str, Any]:
        launch = parse_fund_launch(
            tenant_id=tenant_id, user_id=user_id, actor_id=actor_id, registry=self.registry,
            equity_collection=self.equity_collection, local_today=self._local_today,
            fund_code=fund_code, as_of_date=as_of_date, symbols=symbols,
            start_date=start_date, end_date=end_date, dimensions=dimensions, equity_dimensions=equity_dimensions,
            mode=mode, max_concurrency=max_concurrency, publish_when_complete=publish_when_complete,
            idempotency_key=idempotency_key, investment_cycle=investment_cycle,
            origin=origin, subscription_id=subscription_id, subscription_claim_until=subscription_claim_until,
        )
        job_id, created = create_or_replay_fund(self.store, launch, self._collection_time)
        if submit and created:
            self.submit(job_id)
        return self.get_job(job_id, tenant_id=tenant_id, user_id=user_id)

    def submit(self, job_id: str) -> None:
        with self._lock:
            future = self._futures.get(job_id)
            if future is not None and not future.done():
                return
            with self.database.session() as session:
                job = session.get(MarketDataCollectionJob, job_id)
                if (
                    job is None
                    or job.job_type != FUND_HOLDING_JOB_TYPE
                    or job.status != CollectionStatus.QUEUED.value
                    or job.cancel_requested
                ):
                    return
            cancellation = self._cancellations.setdefault(job_id, Event())
            cancellation.clear()
            future = self._executor.submit(
                self._run_job,
                job_id,
                cancellation,
            )
            self._futures[job_id] = future
            future.add_done_callback(
                lambda completed, target=job_id: self._release_future(
                    target,
                    completed,
                    recovery=False,
                )
            )

    def run_job_now(self, job_id: str) -> None:
        with self._lock:
            cancellation = self._cancellations.setdefault(job_id, Event())
            cancellation.clear()
        try:
            self._run_job(job_id, cancellation)
        finally:
            self._release_idle_cancellation(job_id)

    def retry_failed(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        symbols: list[str] | None = None,
        dimensions: list[str] | None = None,
        submit: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            requested_symbols, requested_dimensions = parse_retry_scope(
                symbols, dimensions, self.equity_collection.registry,
            )
            with self.database.session() as session:
                job = fund_collection_jobs.owned_parent_job(
                    session, job_id, tenant_id=tenant_id, user_id=user_id, lock=True,
                )
                retry = select_fund_retry(session, job, requested_symbols, requested_dimensions)
                checkpoint = self.project_profile_dependency_gaps(
                    session, job, retry.checkpoint, registry=self.equity_collection.registry,
                )
                enqueue_fund_retry(job, retry, checkpoint, actor_id, self._collection_time)
            if submit:
                self.submit(job_id)
            return self.get_job(job_id, tenant_id=tenant_id, user_id=user_id)

    def get_job(self, job_id: str, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            job = fund_collection_jobs.owned_parent_job(
                session,
                job_id,
                tenant_id=tenant_id,
                user_id=user_id,
            )
            return self._job_payload(session, job)

    def confirm_freeze(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        proposal_hash: str,
        acknowledge_degraded: bool = False,
        accept_degraded: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            with self.database.session() as session:
                job = fund_collection_jobs.owned_parent_job(
                    session, job_id, tenant_id=tenant_id, user_id=user_id
                )
                published = job.checkpoint_json.get("publication", {}).get("status") == "published"
            # Keep a changed proposal available for the next confirmation.
            if not published:
                self.publication.refresh_candidate(job_id)
            self.publication.confirm_freeze(
                job_id,
                proposal_hash=proposal_hash,
                acknowledge_degraded=acknowledge_degraded or accept_degraded,
                published_by=actor_id,
            )
            return self.get_job(job_id, tenant_id=tenant_id, user_id=user_id)

    def start_agent_recovery(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            with self.database.session() as session:
                job = fund_collection_jobs.owned_parent_job(
                    session, job_id, tenant_id=tenant_id, user_id=user_id, lock=True,
                )
                child_ids = enqueue_recovery(job, actor_id, self._collection_time)
            self._submit_agent_recovery(
                job_id, tenant_id=tenant_id, user_id=user_id, actor_id=actor_id, child_ids=child_ids,
            )
            return self.get_job(job_id, tenant_id=tenant_id, user_id=user_id)

    def _submit_agent_recovery(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        child_ids: list[str],
    ) -> None:
        with self._lock:
            future = self._recovery_futures.get(job_id)
            if future is not None and not future.done():
                return
            with self.database.session() as session:
                job = session.get(MarketDataCollectionJob, job_id)
                if job is None:
                    return
                checkpoint = fund_collection_jobs.parse_fund_checkpoint(job)
                recovery = fund_collection_jobs.parse_agent_recovery(checkpoint)
                if job.job_type != FUND_HOLDING_JOB_TYPE or recovery.get("status") != "queued":
                    return
            cancellation = self._cancellations.setdefault(job_id, Event())
            cancellation.clear()
            future = self._executor.submit(
                self.recovery.run_recovery,
                job_id,
                tenant_id,
                user_id,
                actor_id,
                child_ids,
                cancellation,
            )
            self._recovery_futures[job_id] = future
            future.add_done_callback(
                lambda completed, target=job_id: self._release_future(
                    target,
                    completed,
                    recovery=True,
                )
            )

    def _release_future(
        self,
        job_id: str,
        future: Future[None],
        *,
        recovery: bool,
    ) -> None:
        with self._lock:
            futures = self._recovery_futures if recovery else self._futures
            if futures.get(job_id) is future:
                futures.pop(job_id, None)
            self._release_idle_cancellation(job_id)

    def _release_idle_cancellation(self, job_id: str) -> None:
        with self._lock:
            normal = self._futures.get(job_id)
            recovery = self._recovery_futures.get(job_id)
            if (normal is None or normal.done()) and (
                recovery is None or recovery.done()
            ):
                self._cancellations.pop(job_id, None)

    def cancel(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            with self.database.session() as session:
                job = fund_collection_jobs.owned_parent_job(
                    session, job_id, tenant_id=tenant_id, user_id=user_id, lock=True,
                )
                child_ids = request_fund_cancellation(session, job, self._collection_time)
                if child_ids is None:
                    return self._job_payload(session, job)
            # Final success is persisted under the same lock, so setting this
            # event linearizes cancellation ahead of any later completion.
            self._cancellations.setdefault(job_id, Event()).set()

        cancel_child = getattr(self.equity_collection, "cancel", None)
        if callable(cancel_child):
            for child_id in child_ids:
                try:
                    cancel_child(
                        child_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        actor_id=actor_id,
                    )
                except CollectionJobError as exc:
                    # The child may have reached a terminal state between the
                    # ownership query and propagation; parent cancellation is
                    # still authoritative.
                    record_runtime_failure("fund.cancel_child", exc)
        with self._lock, self.database.session() as session:
            fund_collection_jobs.cancel_linked_active_children(
                session,
                parent_job_id=job_id,
                now=self._collection_time(),
                reason="parent fund holding collection was cancelled",
            )
        return self.get_job(job_id, tenant_id=tenant_id, user_id=user_id)

    def resume_pending(self, *, resume_subscription_jobs: bool = True) -> list[str]:
        with self._lock:
            with self.database.session() as session:
                plan = select_pending(
                    session, now=self._collection_time(), resume_subscription_jobs=resume_subscription_jobs,
                )
            cancel_child = getattr(self.equity_collection, "cancel", None)
            if callable(cancel_child):
                for cancel_spec in plan.cancellations:
                    try:
                        cancel_child(**cancel_spec)
                    except CollectionJobError as exc:
                        # A child that settled during restart must not prevent the other submissions.
                        record_runtime_failure("fund.resume_child_cancel", exc)
            if plan.child_ids:
                self._resume_equity_agent_children(plan.child_ids)
            for job_id in plan.job_ids:
                self.submit(job_id)
            for spec in plan.recoveries:
                self._submit_agent_recovery(**spec)
            return list(
                dict.fromkeys(
                    [*plan.job_ids, *(spec["job_id"] for spec in plan.recoveries)]
                )
            )

    def _resume_equity_agent_children(self, child_ids: Iterable[str]) -> int:
        resume_children = getattr(
            self.equity_collection,
            "resume_agent_recovery_jobs",
            None,
        )
        if not callable(resume_children):
            resume_children = getattr(
                getattr(self.equity_collection, "delegate", None),
                "resume_agent_recovery_jobs",
                None,
            )
        if not callable(resume_children):
            return 0
        return int(resume_children(list(dict.fromkeys(child_ids))) or 0)

    def close(self) -> None:
        with self._lock:
            for cancellation in self._cancellations.values():
                cancellation.set()
        self._executor.shutdown(wait=False, cancel_futures=False)
        if self._owns_equity_collection:
            self.equity_collection.close()

    @trace_collection
    def _run_job(self, job_id: str, cancellation: Event) -> None:
        lease_owner: str | None = None
        heartbeat_stop = Event()
        lease_lost = Event()
        durable_cancel = Event()
        heartbeat: Thread | None = None
        try:
            claimed = self._claim(job_id)
            if claimed is None:
                return
            lease_owner = claimed["lease_owner"]
            heartbeat = Thread(
                target=self.leases.heartbeat,
                args=(
                    job_id,
                    claimed["task_id"],
                    claimed["lease_owner"],
                    claimed["lease_until"],
                    heartbeat_stop,
                    lease_lost,
                    durable_cancel,
                ),
                name=f"fund-holding-lease-{job_id}",
                daemon=True,
            )
            heartbeat.start()
            worker_cancellation = CancellationView(
                cancellation,
                durable_cancel,
                lease_lost,
            )
            snapshot, bundle, holdings = self.snapshots.prepare_holdings(
                claimed, worker_cancellation, self.adapter,
            )
            if worker_cancellation.is_set():
                raise FundExpansionCancelled()
            child_runs = self._run_equity_children(
                claimed, holdings=holdings, cancellation=worker_cancellation,
            )
            self._settle_holdings(claimed, worker_cancellation, snapshot, bundle, holdings, child_runs)
            if claimed["publish_when_complete"]:
                self._confirm_subscription(job_id)
        except FundExpansionLeaseLost as exc:
            # The new owner is solely responsible for the terminal transition.
            record_runtime_failure("fund.collection_lease_lost", exc)
        except FundExpansionCancelled:
            if not lease_lost.is_set():
                self.results.cancel_parent(
                    job_id,
                    lease_owner=lease_owner,
                )
        except FundExpansionFailure as exc:
            if not lease_lost.is_set():
                self.results.fail_parent(
                    job_id,
                    exc,
                    lease_owner=lease_owner,
                )
        except Exception as exc:  # noqa: BLE001 - worker boundary persists a safe summary
            record_runtime_failure("fund.worker", exc)
            if not lease_lost.is_set():
                self.results.fail_parent(
                    job_id,
                    FundExpansionFailure(
                        "fund_holding_worker_failed",
                        f"{exc.__class__.__name__}: 基金持仓扩展执行失败",
                        provider_status="worker_error",
                        retryable=True,
                    ),
                    lease_owner=lease_owner,
                )
        finally:
            heartbeat_stop.set()
            if heartbeat is not None:
                heartbeat.join(timeout=1.0)

    def _settle_holdings(
        self, claimed: FundClaim, worker_cancellation: CancellationView,
        snapshot: MarketDataSnapshot, bundle: MarketDataBundle | None, holdings: list[Mapping[str, Any]],
        child_runs: list[FundChildRun],
    ) -> None:
        self.leases.raise_if_cancelled(
            claimed["job_id"],
            worker_cancellation,
            lease_owner=claimed["lease_owner"],
        )
        remaining = {
            holding["symbol"]: self._missing_equity_dimensions(
                holding["symbol"],
                claimed["as_of_date"],
                claimed["equity_dimensions"],
            )
            for holding in holdings
        }
        stock_bundles: dict[str, dict[str, str]] = {}
        for holding in holdings:
            self.leases.raise_if_cancelled(
                claimed["job_id"],
                worker_cancellation,
                lease_owner=claimed["lease_owner"],
            )
            symbol = str(holding["symbol"])
            if remaining[symbol]:
                continue
            if claimed["publish_when_complete"]:
                stock_bundle = self._ensure_equity_bundle(
                    symbol,
                    claimed["as_of_date"],
                )
                if stock_bundle is None:
                    remaining[symbol] = ["published_bundle"]
                    continue
                stock_bundles[symbol] = {
                    "bundle_id": stock_bundle.id,
                    "manifest_hash": stock_bundle.manifest_hash,
                }
        completed_count = sum(
            not dimensions
            and (not claimed["publish_when_complete"] or symbol in stock_bundles)
            for symbol, dimensions in remaining.items()
        )
        with self._lock:
            self.leases.raise_if_cancelled(
                claimed["job_id"],
                worker_cancellation,
                lease_owner=claimed["lease_owner"],
            )
            completed = self.results.complete_parent(
                claimed,
                snapshot=snapshot,
                bundle=bundle,
                holdings=holdings,
                child_runs=child_runs,
                remaining=remaining,
                completed_count=completed_count,
                stock_bundles=stock_bundles,
            )
            if not completed:
                raise FundExpansionLeaseLost()

    def _confirm_subscription(self, job_id: str) -> None:
        # Completion commits the candidate. Confirm only what readers can also see.
        with self.database.session() as session:
            finished = session.get(MarketDataCollectionJob, job_id)
            if finished is None:
                return
            candidate = parse_subscription_candidate(finished)
        if candidate is not None and "degraded_0_basic" not in candidate["gap_reasons"]:
            try:
                self.publication.confirm_freeze(
                    job_id, proposal_hash=candidate["proposal_hash"], acknowledge_degraded=True,
                    published_by="fund_holding_subscription",
                )
            except CollectionJobError as exc:
                # The completed collection remains available for manual confirmation.
                record_runtime_failure("fund.subscription_freeze", exc)

    def _claim(self, job_id: str) -> FundClaim | None:
        with self._lock, self.database.session() as session:
            job = fund_collection_jobs.lock_fund_job(session, job_id)
            if (
                job is None
                or job.cancel_requested
                or job.status != CollectionStatus.QUEUED.value
            ):
                return None
            task = fund_collection_jobs.parent_task(session, job.id)
            if task.status != CollectionStatus.QUEUED.value:
                return None
            now = self._collection_time()
            worker_id = f"fund-holding:{generate_ulid()}"
            lease_until = now + fund_collection_leases.LEASE_DURATION
            job.status = CollectionStatus.RUNNING.value
            job.started_at = job.started_at or now
            job.updated_at = now
            job.lease_owner = worker_id
            job.lease_until = lease_until
            task.status = CollectionStatus.RUNNING.value
            task.attempt_count += 1
            task.lease_owner = worker_id
            task.lease_until = lease_until
            task.updated_at = now
            request = CollectionJobRequest.from_db(job.request_json)
            checkpoint = fund_collection_jobs.parse_fund_checkpoint(job)
            return {
                "job_id": job.id,
                "task_id": task.id,
                "lease_owner": worker_id,
                "lease_until": lease_until,
                "tenant_id": job.tenant_id,
                "user_id": job.user_id,
                "actor_id": job.requested_by,
                "origin": job.origin,
                "subscription_id": job.subscription_id,
                "fund_code": request.fund_code or task.symbol,
                "as_of_date": task.start_date,
                "mode": job.mode,
                "max_concurrency": job.max_concurrency,
                "publish_when_complete": bool(job.publish_when_complete),
                "investment_cycle": request.investment_cycle or "long_term",
                "equity_dimensions": list(
                    request.equity_dimensions
                    or self.equity_collection.registry.dimension_ids
                ),
                "retry_scope_by_symbol": fund_collection_jobs.parse_fund_retry_scope(checkpoint),
                "attempt": task.attempt_count,
                "checkpoint": checkpoint,
            }

    def _collect_historical_fund_snapshot(
        self,
        claimed: FundClaim,
        *,
        cancellation: Event | CancellationView,
    ) -> Mapping[str, Any]:
        loader = self.fund_snapshot_loader
        if loader is None:
            FundSnapshotSkill = finance.fund_snapshots.FundSnapshotSkill

            loader = FundSnapshotSkill()
        call = getattr(loader, "run_holdings_as_of", None)
        if not callable(call):
            raise FundExpansionFailure(
                "fund_historical_pit_unavailable",
                "历史日没有已落库快照，且基金数据源不支持带公告证据的历史重建",
                provider_status="pit_not_supported",
                retryable=False,
            )
        call_kwargs: dict[str, Any] = {
            "query": (
                f"重建基金 {claimed['fund_code']} 在 "
                f"{claimed['as_of_date'].isoformat()} 可见的前十大持仓"
            ),
            "fund_code": claimed["fund_code"],
            "as_of_date": claimed["as_of_date"],
            "investment_cycle": claimed["investment_cycle"],
        }
        try:
            parameters = tuple(signature(call).parameters.values())
        except (TypeError, ValueError):
            parameters = ()
        if any(
            parameter.name == "cancellation" or parameter.kind == Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            call_kwargs["cancellation"] = cancellation
        payload = call(**call_kwargs)
        if not isinstance(payload, Mapping):
            raise TypeError("historical fund snapshot loader must return a mapping")
        return payload

    def _collect_current_fund_snapshot(
        self,
        claimed: FundClaim,
        *,
        cancellation: Event | CancellationView,
    ) -> Mapping[str, Any]:
        loader = self.fund_snapshot_loader
        if loader is None:
            FundSnapshotSkill = finance.fund_snapshots.FundSnapshotSkill

            loader = FundSnapshotSkill()
        run = getattr(loader, "run", None)
        call = run if callable(run) else loader
        if not callable(call):
            raise TypeError("fund_snapshot_loader must be callable or expose run()")
        call_kwargs: dict[str, Any] = {
            "query": f"显式采集基金 {claimed['fund_code']} 前十大持仓",
            "fund_codes": [claimed["fund_code"]],
            "fund_category": None,
            "candidate_pool_size": 1,
            "investment_cycle": claimed["investment_cycle"],
        }
        try:
            parameters = tuple(signature(call).parameters.values())
        except (TypeError, ValueError):
            parameters = ()
        if any(
            parameter.name == "cancellation" or parameter.kind == Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            call_kwargs["cancellation"] = cancellation
        payload = call(**call_kwargs)
        if not isinstance(payload, Mapping):
            raise TypeError("FundSnapshotSkill must return a mapping")
        return payload

    def _run_equity_children(
        self,
        claimed: FundClaim,
        *,
        holdings: list[Mapping[str, Any]],
        cancellation: Event | CancellationView,
    ) -> list[FundChildRun]:
        recovered_runs = self._resume_pending_equity_children(
            claimed,
            cancellation=cancellation,
        )
        if recovered_runs:
            # One parent attempt owns one provider wave.  Re-evaluate coverage
            # in _run_job after the recovered children finish; any remaining
            # gap is retried explicitly instead of being called a second time
            # during this restart pass.
            return recovered_runs

        groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
        retry_scope = claimed["retry_scope_by_symbol"]
        archive_requested = bool(
            claimed["origin"] == "manual"
            and getattr(self.equity_collection, "research_archive_enabled", False)
        )
        for holding in holdings:
            symbol = str(holding["symbol"])
            if retry_scope and symbol not in retry_scope:
                continue
            requested_dimensions = (
                [
                    dimension
                    for dimension in claimed["equity_dimensions"]
                    if dimension in set(retry_scope[symbol])
                ]
                if retry_scope
                else claimed["equity_dimensions"]
            )
            missing = tuple(
                requested_dimensions
                if retry_scope or claimed["mode"] == "force_all"
                else self._missing_equity_dimensions(
                    symbol,
                    claimed["as_of_date"],
                    requested_dimensions,
                )
            )
            if archive_requested and not retry_scope:
                # A full explicit fund job includes research documents even
                # when all structured rows already exist. The child reuses
                # those rows and only acquires their still-missing evidence.
                with self.database.session() as session:
                    research_missing = research_archive_gap_dimensions(
                        MarketDataRepository(session),
                        registry=self.equity_collection.registry,
                        symbol=symbol,
                        market=market_scope(symbol)[0],
                        as_of_date=claimed["as_of_date"],
                        dimensions=requested_dimensions,
                    )
                missing_set = {*missing, *research_missing}
                missing = tuple(
                    dimension
                    for dimension in requested_dimensions
                    if dimension in missing_set
                )
            if missing:
                groups[missing].append(symbol)

        child_runs: list[FundChildRun] = []
        for dimensions, symbols in sorted(groups.items(), key=lambda item: item[1]):
            self.leases.raise_if_cancelled(
                claimed["job_id"],
                cancellation,
                lease_owner=claimed["lease_owner"],
            )
            idempotency_key = self._child_idempotency_key(
                claimed["job_id"],
                symbols=symbols,
                dimensions=dimensions,
            )
            child = self.equity_collection.create_job(
                tenant_id=claimed["tenant_id"],
                user_id=claimed["user_id"],
                actor_id=claimed["actor_id"],
                symbols=symbols,
                start_date=claimed["as_of_date"],
                end_date=claimed["as_of_date"],
                dimensions=list(dimensions),
                mode="force_all" if retry_scope else claimed["mode"],
                max_concurrency=claimed["max_concurrency"],
                publish_when_complete=bool(claimed["publish_when_complete"]),
                idempotency_key=idempotency_key,
                origin=claimed["origin"],
                subscription_id=claimed["subscription_id"],
                parent_job_id=claimed["job_id"],
                submit=False,
                include_research_archive=archive_requested,
            )
            run: FundChildRun = {
                "job_id": child["id"],
                "symbols": list(symbols),
                "dimensions": list(dimensions),
                "status": child["status"],
                "attempt": claimed["attempt"],
            }
            if not self.results.append_child_checkpoint(
                claimed["job_id"],
                claimed["task_id"],
                run,
                lease_owner=claimed["lease_owner"],
            ):
                raise FundExpansionLeaseLost()
            self.equity_collection.run_job_now(child["id"])
            self.leases.raise_if_cancelled(
                claimed["job_id"],
                cancellation,
                lease_owner=claimed["lease_owner"],
            )
            completed = self.equity_collection.get_job(
                child["id"],
                tenant_id=claimed["tenant_id"],
                user_id=claimed["user_id"],
            )
            run["status"] = completed["status"]
            child_runs.append(run)
            if not self.results.replace_child_checkpoint(
                claimed["job_id"],
                claimed["task_id"],
                run,
                lease_owner=claimed["lease_owner"],
            ):
                raise FundExpansionLeaseLost()
        return child_runs

    def _child_idempotency_key(
        self,
        parent_job_id: str,
        *,
        symbols: list[str],
        dimensions: tuple[str, ...],
    ) -> str:
        """Return a restart-stable key and advance only after terminal work.

        The persisted generation solves two distinct cases: an active child is
        always reclaimed after a crash, while a later explicit retry of the
        exact same unresolved scope still receives a fresh executable job.
        """

        scope_hash = canonical_hash(
            {
                "parent_job_id": parent_job_id,
                "symbols": symbols,
                "dimensions": dimensions,
            }
        )[:20]
        base_key = f"fund-child:{parent_job_id}:{scope_hash}"
        with self.database.session() as session:
            children = list(
                session.scalars(
                    select(MarketDataCollectionJob).where(
                        MarketDataCollectionJob.parent_job_id == parent_job_id,
                        MarketDataCollectionJob.job_type.in_(
                            EQUITY_COLLECTION_JOB_TYPES
                        ),
                    )
                )
            )
            same_scope_count = sum(
                list(child.symbols_json or []) == list(symbols)
                and list(child.dimensions_json or []) == list(dimensions)
                for child in children
            )
        return base_key if same_scope_count == 0 else f"{base_key}:{same_scope_count}"

    def _resume_pending_equity_children(
        self,
        claimed: FundClaim,
        *,
        cancellation: Event | CancellationView,
    ) -> list[FundChildRun]:
        """Reclaim queued/running children exclusively owned by this parent.

        The database parent link is also consulted because a process can stop
        after the child transaction commits but just before its id is appended
        to the parent's checkpoint.
        """

        with self.database.session() as session:
            parent = fund_collection_jobs.lock_fund_job(session, claimed["job_id"])
            parent_task = session.get(
                MarketDataCollectionTask,
                claimed["task_id"],
            )
            now = self._collection_time()
            if (
                parent is None
                or parent_task is None
                or not fund_collection_leases.owns_active_parent_lease(
                    parent,
                    parent_task,
                    lease_owner=claimed["lease_owner"],
                    now=now,
                )
            ):
                raise FundExpansionLeaseLost()
            checkpoint_ids = (
                {
                    str(job_id)
                    for job_id in dict(parent.checkpoint_json or {}).get(
                        "child_job_ids", []
                    )
                    if str(job_id).strip()
                }
                if parent is not None
                else set()
            )
            linked_children = list(
                session.scalars(
                    select(MarketDataCollectionJob)
                    .where(
                        MarketDataCollectionJob.parent_job_id == claimed["job_id"],
                        MarketDataCollectionJob.job_type.in_(
                            EQUITY_COLLECTION_JOB_TYPES
                        ),
                        MarketDataCollectionJob.status.in_(
                            (
                                CollectionStatus.QUEUED.value,
                                CollectionStatus.RUNNING.value,
                            )
                        ),
                        MarketDataCollectionJob.cancel_requested.is_(False),
                    )
                    .order_by(
                        MarketDataCollectionJob.created_at,
                        MarketDataCollectionJob.id,
                    )
                )
            )
            pending: list[FundChildRun] = []
            for child in linked_children:
                if (
                    child.tenant_id != claimed["tenant_id"]
                    or child.user_id != claimed["user_id"]
                ):
                    continue
                # Include checkpointed jobs and database-linked orphans.  The
                # latter cover the narrow crash window before checkpointing.
                checkpoint_ids.add(child.id)
                child_tasks = list(
                    session.scalars(
                        select(MarketDataCollectionTask).where(
                            MarketDataCollectionTask.job_id == child.id
                        )
                    )
                )
                running_tasks = [
                    task
                    for task in child_tasks
                    if task.status == CollectionStatus.RUNNING.value
                ]
                reclaimable = bool(
                    child.status == CollectionStatus.RUNNING.value
                    and fund_collection_leases.lease_expired(child.lease_until, now=now)
                    and all(
                        fund_collection_leases.lease_expired(task.lease_until, now=now)
                        for task in running_tasks
                    )
                )
                live = bool(
                    child.status == CollectionStatus.RUNNING.value and not reclaimable
                )
                if not live:
                    child.status = CollectionStatus.QUEUED.value
                    child.lease_owner = None
                    child.lease_until = None
                    child.completed_at = None
                    child.updated_at = now
                    for child_task in running_tasks:
                        child_task.status = CollectionStatus.QUEUED.value
                        child_task.lease_owner = None
                        child_task.lease_until = None
                        child_task.updated_at = now
                        child_task.completed_at = None
                pending.append(
                    {
                        "job_id": child.id,
                        "symbols": list(child.symbols_json or []),
                        "dimensions": list(child.dimensions_json or []),
                        "status": child.status,
                        "attempt": claimed["attempt"],
                        "wait_for_existing": live,
                    }
                )
            if checkpoint_ids:
                checkpoint = dict(parent.checkpoint_json or {})
                checkpoint["child_job_ids"] = sorted(checkpoint_ids)
                parent.checkpoint_json = checkpoint
                parent.updated_at = now

        recovered: list[FundChildRun] = []
        for run in pending:
            self.leases.raise_if_cancelled(
                claimed["job_id"],
                cancellation,
                lease_owner=claimed["lease_owner"],
            )
            if not self.results.append_child_checkpoint(
                claimed["job_id"],
                claimed["task_id"],
                run,
                lease_owner=claimed["lease_owner"],
            ):
                raise FundExpansionLeaseLost()
            if run.pop("wait_for_existing", False):
                completed = self._wait_for_equity_child_or_reclaim(
                    claimed,
                    run["job_id"],
                    cancellation=cancellation,
                )
            else:
                self.equity_collection.run_job_now(run["job_id"])
                self.leases.raise_if_cancelled(
                    claimed["job_id"],
                    cancellation,
                    lease_owner=claimed["lease_owner"],
                )
                completed = self.equity_collection.get_job(
                    run["job_id"],
                    tenant_id=claimed["tenant_id"],
                    user_id=claimed["user_id"],
                )
            run["status"] = completed["status"]
            recovered.append(run)
            if not self.results.replace_child_checkpoint(
                claimed["job_id"],
                claimed["task_id"],
                run,
                lease_owner=claimed["lease_owner"],
            ):
                raise FundExpansionLeaseLost()
        return recovered

    def _wait_for_equity_child_or_reclaim(
        self,
        claimed: FundClaim,
        child_job_id: str,
        *,
        cancellation: Event | CancellationView,
        timeout_seconds: float = 7_200,
    ) -> dict[str, Any]:
        """Reuse one live child; reclaim it only after every lease expires."""

        deadline = monotonic() + max(float(timeout_seconds), 1.0)
        terminal = {
            CollectionStatus.SUCCEEDED.value,
            CollectionStatus.PARTIAL.value,
            CollectionStatus.FAILED.value,
            CollectionStatus.CANCELLED.value,
        }
        while True:
            self.leases.raise_if_cancelled(
                str(claimed["job_id"]),
                cancellation,
                lease_owner=str(claimed["lease_owner"]),
            )
            should_run = False
            with self.database.session() as session:
                # Serialize reclaim on SQLite as well as PostgreSQL.
                locked = session.execute(
                    update(MarketDataCollectionJob)
                    .where(MarketDataCollectionJob.id == child_job_id)
                    .values(updated_at=MarketDataCollectionJob.updated_at)
                )
                child = session.get(MarketDataCollectionJob, child_job_id)
                if locked.rowcount != 1 or child is None:
                    raise FundExpansionFailure(
                        "fund_child_collection_missing",
                        "基金持仓子采集任务已丢失",
                        provider_status="child_job_missing",
                        retryable=True,
                    )
                if child.status in terminal:
                    should_run = False
                elif child.status == CollectionStatus.QUEUED.value:
                    should_run = True
                else:
                    now = self._collection_time()
                    child_tasks = list(
                        session.scalars(
                            select(MarketDataCollectionTask).where(
                                MarketDataCollectionTask.job_id == child_job_id
                            )
                        )
                    )
                    running_tasks = [
                        task
                        for task in child_tasks
                        if task.status == CollectionStatus.RUNNING.value
                    ]
                    reclaimable = bool(
                        child.status == CollectionStatus.RUNNING.value
                        and fund_collection_leases.lease_expired(child.lease_until, now=now)
                        and all(
                            fund_collection_leases.lease_expired(task.lease_until, now=now)
                            for task in running_tasks
                        )
                    )
                    if reclaimable:
                        child.status = CollectionStatus.QUEUED.value
                        child.lease_owner = None
                        child.lease_until = None
                        child.completed_at = None
                        child.updated_at = now
                        for child_task in running_tasks:
                            child_task.status = CollectionStatus.QUEUED.value
                            child_task.lease_owner = None
                            child_task.lease_until = None
                            child_task.completed_at = None
                            child_task.updated_at = now
                        should_run = True
            if child.status in terminal:
                return self.equity_collection.get_job(
                    child_job_id,
                    tenant_id=str(claimed["tenant_id"]),
                    user_id=str(claimed["user_id"]),
                )
            if should_run:
                self.equity_collection.run_job_now(child_job_id)
                return self.equity_collection.get_job(
                    child_job_id,
                    tenant_id=str(claimed["tenant_id"]),
                    user_id=str(claimed["user_id"]),
                )
            if monotonic() >= deadline:
                raise TimeoutError("fund child durable wait timed out")
            Event().wait(0.25)

    def _missing_equity_dimensions(
        self,
        symbol: str,
        as_of_date: date,
        requested_dimensions: list[str],
    ) -> list[str]:
        now = self._collection_time()
        return self.equity_collection.dimensions_needing_collection(
            symbol=symbol,
            market="CN_EQUITY",
            as_of_date=as_of_date,
            dimensions=requested_dimensions,
            exchange_timezone=FUND_EXCHANGE_TIMEZONE,
            now=now,
            cutoff_at=now if as_of_date == self._local_today() else None,
        )

    def _ensure_equity_bundle(self, symbol: str, as_of_date: date):
        """Return a verified stock Bundle, publishing from complete DB data if needed."""

        now = self._collection_time()
        registry = self.equity_collection.registry
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            for candidate in repository.list_bundles(
                symbol=symbol,
                market="CN_EQUITY",
                as_of_date=as_of_date,
                include_invalidated=False,
                limit=20,
            ):
                if (
                    candidate.status != "published"
                    or candidate.invalidated_at is not None
                ):
                    continue
                try:
                    BundleMaterializer(
                        repository,
                        registry=registry,
                    ).materialize(candidate.id)
                except BundleIntegrityError:
                    continue
                return candidate
        try:
            with self.database.session() as session:
                return BundlePublisher(
                    MarketDataRepository(session),
                    registry=registry,
                ).publish(
                    symbol=symbol,
                    market="CN_EQUITY",
                    as_of_date=as_of_date,
                    cutoff_at=now if as_of_date == self._local_today() else None,
                    exchange_timezone=FUND_EXCHANGE_TIMEZONE,
                    published_by="fund_holding_collection",
                    now=now,
                    allow_degraded=as_of_date != self._local_today(),
                )
        except (BundleIntegrityError, IncompleteBundleError, ValueError):
            return None

    @staticmethod
    def project_profile_dependency_gaps(session, job, checkpoint, *, registry, scope_cache=None):
        """Project unfrozen, candidate-less dependencies from the actual rows.

        An existing candidate owns its fixed inputs; a newer stock revision
        cannot silently alter it. No DB write or source request occurs here.
        """
        value = dict(checkpoint)
        value.pop("profile_dependency_gaps", None)
        if value.get("publication_candidate") or (value.get("publication") or {}).get("status") == "published":
            return value
        gaps = {}
        symbols = {str(holding.get("symbol") or "").strip().upper() for holding in value.get("holdings") or []}
        symbols.discard("")
        # The normal/legacy polling path must not resolve 220 full payloads.
        # Read only symbol strings first; JSON string extraction works on both
        # SQLite and PostgreSQL, including a JSON-null/missing marker.
        marked = set(session.scalars(select(MarketDataSnapshot.symbol).where(
            MarketDataSnapshot.symbol.in_(symbols), MarketDataSnapshot.dimension == "0_basic",
            MarketDataSnapshot.as_of_date == job.start_date,
            MarketDataSnapshot.query_manifest_json["company_profile_revision"].as_string().is_not(None),
        ).distinct())) if symbols else set()
        cache = scope_cache if scope_cache is not None else {}
        repository = MarketDataRepository(session)
        resolver = SnapshotResolver(repository, registry=registry)
        for holding in value.get("holdings") or []:
            symbol = str(holding.get("symbol") or "").strip().upper()
            if symbol not in marked:
                continue
            market, zone = market_scope(symbol)
            scope = (symbol, market, zone, job.start_date, registry.contract_version)
            if scope not in cache:
                coverage = resolver.coverage(symbol, market, job.start_date, exchange_timezone=zone)
                cache[scope] = profile_dependencies_pending(session, coverage)
            pending = cache[scope]
            if pending:
                gaps[symbol] = [key for key in registry.dimension_ids if key in pending]
        value["profile_dependency_gaps"] = gaps
        return value

    def _job_payload(self, session, job: MarketDataCollectionJob) -> dict[str, Any]:
        task = fund_collection_jobs.parent_task(session, job.id)
        checkpoint = self.project_profile_dependency_gaps(session, job, dict(job.checkpoint_json or {}),
                                                           registry=self.equity_collection.registry)
        # Detail/create/retry responses must use the same slot projection as
        # list polling. Omitting it hides retryable gaps from API consumers.
        child_tasks = list(
            session.scalars(
                select(MarketDataCollectionTask)
                .join(
                    MarketDataCollectionJob,
                    MarketDataCollectionTask.job_id == MarketDataCollectionJob.id,
                )
                .where(
                    MarketDataCollectionJob.parent_job_id == job.id,
                    MarketDataCollectionJob.tenant_id == job.tenant_id,
                    MarketDataCollectionJob.user_id == job.user_id,
                )
            )
        )
        child_results = list(session.scalars(
            select(MarketDataCollectionTaskResult).where(
                MarketDataCollectionTaskResult.task_id.in_([row.id for row in child_tasks])
            )
        )) if child_tasks else []
        portfolio_summary = summarize_fund_portfolio(
            checkpoint=checkpoint,
            child_tasks=child_tasks,
            child_results=child_results,
            dimensions_per_holding=len(self.equity_collection.registry.dimension_ids),
            dimension_ids=self.equity_collection.registry.dimension_ids,
            top_n=10,
        )
        strict_missing = fund_gap_dimensions(checkpoint, child_tasks=child_tasks)
        expanded_holdings = [
            {
                **holding,
                "missing_dimensions": list(
                    strict_missing.get(str(holding.get("symbol") or "").upper(), [])
                ),
            }
            for holding in list(checkpoint.get("holdings") or [])
        ]
        return {
            "id": job.id,
            "job_id": job.id,
            "job_type": job.job_type,
            "parent_job_id": job.parent_job_id,
            "origin": job.origin,
            "subscription_id": job.subscription_id,
            "mode": job.mode,
            "status": project_fund_parent_status(
                status=job.status,
                checkpoint=checkpoint,
                child_tasks=child_tasks,
            ),
            "asset_family": "fund",
            "top_n": 10,
            "symbols": list(job.symbols_json or []),
            "dimensions": list(job.dimensions_json or []),
            "start_date": job.start_date.isoformat(),
            "end_date": job.end_date.isoformat(),
            "max_concurrency": max(
                MIN_COLLECTION_CONCURRENCY,
                min(int(job.max_concurrency), MAX_COLLECTION_CONCURRENCY),
            ),
            "publish_when_complete": job.publish_when_complete,
            "progress": CollectionJobProgress.from_db(job.progress_json).public_payload(),
            "portfolio_summary": portfolio_summary,
            "checkpoint": checkpoint,
            "agent_recovery": checkpoint.get("agent_recovery"),
            **fund_collection_publication.publication_fields(job, checkpoint),
            "expanded_holdings": expanded_holdings,
            "child_collection_job_ids": list(checkpoint.get("child_job_ids") or []),
            "cancel_requested": job.cancel_requested,
            "error_summary": job.error_summary,
            "created_at": iso(job.created_at),
            "started_at": iso(job.started_at),
            "completed_at": iso(job.completed_at),
            "tasks": [
                {
                    "id": task.id,
                    "symbol": task.symbol,
                    "market": task.market,
                    "dimension_id": task.dimension,
                    "start_date": task.start_date.isoformat(),
                    "end_date": task.end_date.isoformat(),
                    "status": task.status,
                    "attempt_count": task.attempt_count,
                    "max_attempts": task.max_attempts,
                    "retryable": task.retryable,
                    "next_retry_at": iso(task.next_retry_at),
                    "error_code": task.last_error_code,
                    "error_message": task.last_error_message,
                }
            ],
        }

    def _collection_time(self) -> datetime:
        return require_aware_utc(self._clock(), field_name="fund holding collection clock")

    def _local_today(self) -> date:
        return self._collection_time().astimezone(ZoneInfo(FUND_EXCHANGE_TIMEZONE)).date()


__all__ = [
    "FUND_EXCHANGE_TIMEZONE",
    "FUND_HOLDING_JOB_TYPE",
    "FUND_MARKET",
    "FundHoldingCollectionCoordinator",
]
