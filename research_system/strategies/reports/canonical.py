"""Reserve canonical holding analyses, then publish under the original owner and input hash."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from threading import RLock
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from research_system.common import hashing
from research_system.common.records import (
    iter_record_items,
    parse_optional_list,
    parse_optional_record,
    parse_record_field,
)
from research_system.common.timeutil import optional_timestamp_utc
from research_system.contracts.report_sources import HoldingReportSource
from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.contracts import JobStatus, StrategyDocument
from research_system.strategies.factors import extract_uzi_score
from research_system.strategies.jobs.recovery import ChildBatch
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import CanonicalUziAnalysis, DailyReportNode
from research_system.strategies.reports.batch_runner import (
    JobControlRequested,
    PreparedDay,
    Reservation,
    ReusedAnalyses,
)
from research_system.strategies.service import OwnerScope

_SLIM_SYNTHESIS_KEYS = frozenset({
    "ticker", "name", "overall_score", "verdict_label", "verdict_detail",
    "fundamental_score", "panel_consensus", "consensus_valid", "school_lock",
    "school_scores", "short_consensus", "institutional_modeling",
    "detected_style", "style_label_cn", "style_explanation", "quant_signal",
    "agent_reviewed", "panel_insights", "debate", "great_divide", "risks",
    "buy_zones", "friendly", "dashboard", "battle_plan", "summary",
})
_SLIM_PANEL_KEYS = frozenset({
    "ticker", "panel_consensus", "consensus_valid", "hollow_verdicts",
    "hollow_pct", "hollow_ids", "consensus_warning", "vote_distribution",
    "signal_distribution", "abstention_distribution", "school_scores",
    "long_active", "short_consensus", "consensus_formula",
})
_SLIM_NODE_KEEP_KEYS = frozenset({
    "source_commit", "methodology_version", "profile", "agent_workflow_mode",
    "school", "critical_count", "warning_count", "report_allowed",
    "quality_status", "holding_context", "uzi_overall_score",
    "canonical_run_id", "report_stage", "input_preflight", "recovery",
    "reference_price_evidence", "supported", "canonical_reused",
    "canonical_artifact_id", "canonical_content_hash",
    "context_link_artifact_id",
})


def parse_slim_qualitative_execution(qe: object) -> dict[str, object] | None:
    qe = parse_optional_record(qe)
    if qe is None:
        return None
    kept: dict[str, object] = {}
    for key in ("pending_evidence", "input_gaps", "errors"):
        val = qe.get(key)
        if val:
            kept[key] = deepcopy(val)
    return kept or None


def parse_slim_self_review(sr: object) -> dict[str, object] | None:
    sr = parse_optional_record(sr)
    if sr is None:
        return None
    kept: dict[str, object] = {}
    issues = sr.get("issues")
    if isinstance(issues, list) and issues:
        kept["issues"] = deepcopy(issues)
    exec_status = sr.get("execution_status")
    if isinstance(exec_status, dict):
        failure_records = exec_status.get("failure_records")
        if isinstance(failure_records, list) and failure_records:
            kept["execution_status"] = {"failure_records": deepcopy(failure_records)}
    return kept or None


def can_slim_holding_uzi_source(status: str, source: Mapping[str, Any]) -> bool:
    """Only completed, report-allowed nodes with zero critical issues can be slimmed."""
    return (
        status == "completed"
        and source.get("report_allowed") is True
        and int(source.get("critical_count") or 0) == 0
    )


def parse_slim_raw(raw: Mapping[str, object]) -> dict[str, object]:
    dims = parse_optional_record(raw.get("dimensions"))
    slim_dims: dict[str, dict[str, object]] = {}
    if dims is not None:
        basic_data = parse_record_field(dims.get("0_basic"), "data")
        if basic_data is not None and basic_data.get("price") is not None:
            slim_dims["0_basic"] = {
                "data": {
                    k: basic_data[k]
                    for k in ("code", "name", "price", "currency")
                    if k in basic_data
                }
            }
        for dim_key, dim_val in iter_record_items(dims.items()):
            obs = dim_val.get("_market_data_observation")
            reason_code = obs.get("reason_code") if isinstance(obs, dict) else None
            if reason_code:
                slim_dims.setdefault(dim_key, {})["_market_data_observation"] = {
                    "reason_code": reason_code,
                }
    slim_raw: dict[str, object] = {
        "ticker": raw.get("ticker"),
        "market": raw.get("market"),
        "dimension_count": raw.get("dimension_count") or (len(dims) if dims is not None else 0),
        "omitted_in_replay": True,
    }
    if slim_dims:
        slim_raw["dimensions"] = slim_dims
    return slim_raw


def parse_slim_result_row(row: object) -> object:
    record = parse_optional_record(row)
    return row if record is None else _slim_result_fields(record)


def _slim_result_fields(row: Mapping[str, object]) -> dict[str, object]:
    slim: dict[str, object] = {}
    for k in ("symbol", "school", "report_allowed", "quality_status", "agent_workflow_mode"):
        if k in row:
            slim[k] = row[k]
    raw = row.get("raw")
    if isinstance(raw, dict):
        slim["raw"] = parse_slim_raw(raw)
    dimensions = parse_optional_record(row.get("dimensions"))
    if dimensions is not None:
        slim["dimensions"] = dimensions
    for name, keys in (
        ("panel", _SLIM_PANEL_KEYS),
        ("synthesis", _SLIM_SYNTHESIS_KEYS),
        ("integrity", {"status", "quality_status", "report_allowed", "critical_count", "warning_count"}),
    ):
        section = parse_optional_record(row.get(name))
        if section is not None:
            slim[name] = {k: v for k, v in section.items() if k in keys}
    slim_qe = parse_slim_qualitative_execution(row.get("qualitative_execution"))
    if slim_qe:
        slim["qualitative_execution"] = slim_qe
    slim_sr = parse_slim_self_review(row.get("self_review"))
    if slim_sr:
        slim["self_review"] = slim_sr
    history = parse_optional_list(row.get("recovery_history"))
    if history:
        slim["recovery_history"] = deepcopy(history)
    return slim


def slim_holding_uzi_source(source: dict[str, object]) -> dict[str, object]:
    """Keep hot structured factors and repair metadata; full prose stays in canonical_run_id."""
    if not source:
        return source
    slim: dict[str, object] = {
        k: source[k] for k in _SLIM_NODE_KEEP_KEYS if k in source
    }
    history = parse_optional_list(source.get("recovery_history"))
    if history:
        slim["recovery_history"] = deepcopy(history)
    slim_qe = parse_slim_qualitative_execution(source.get("qualitative_execution"))
    if slim_qe:
        slim["qualitative_execution"] = slim_qe
    slim_sr = parse_slim_self_review(source.get("self_review"))
    if slim_sr:
        slim["self_review"] = slim_sr
    results = parse_optional_list(source.get("results"))
    if results is not None:
        slim["results"] = [parse_slim_result_row(row) for row in results]
    if any(k in source for k in ("dimensions", "panel", "synthesis", "raw")):
        row_slim = _slim_result_fields(source)
        for k in ("raw", "dimensions", "panel", "synthesis"):
            if k in row_slim:
                slim[k] = row_slim[k]
    slim["storage_mode"] = "slim_v1"
    return slim


def uzi_pin_hash(document: StrategyDocument) -> str:
    return hashing.content_hash(
        {
            "uzi_methodology_version": document.pins.uzi_methodology_version,
            "uzi_source_commit": document.pins.uzi_source_commit,
            "model_id": document.pins.model_id,
            "model_parameters": document.pins.model_parameters,
            "prompt_hash": document.pins.prompt_hash,
            "output_schema_versions": document.pins.output_schema_versions,
            "research_profile": document.report_inputs.research_profile,
        }
    )


def canonical_uzi_key(
    symbol: str,
    as_of: date,
    pin_hash: str,
    manifest_hash: str = "legacy-unverified",
) -> str:
    input_hash = hashing.content_hash(
        {
            "symbol": symbol,
            "as_of": as_of.isoformat(),
            "uzi_pin_set_hash": pin_hash,
            "market_data_manifest_hash": manifest_hash,
        }
    )
    return (
        f"uzi:{symbol}:{as_of.isoformat()}:{pin_hash}:"
        f"{manifest_hash}:{input_hash}"
    )


UziSource = tuple[dict[str, Any], str | None, str | None, float, list[str]]
PriceVerifier = Callable[[dict[str, Any] | None, str, dict[str, Any]], Mapping[str, Any]]


class SourceReader(Protocol):
    def __call__(
        self, scope: OwnerScope, item: Mapping[str, Any], *, previous: DailyReportNode | None,
        report_manifest: dict[str, Any] | None,
    ) -> UziSource: ...


def read_uzi_source(
    artifacts_for: Callable[[str, OwnerScope], Sequence[Mapping[str, Any]]],
    verify_price: PriceVerifier,
    scope: OwnerScope,
    item: Mapping[str, Any],
    *,
    previous: DailyReportNode | None,
    report_manifest: dict[str, Any] | None,
) -> UziSource:
    if item.get("canonical_reused") and previous is not None:
        stored = HoldingReportSource.from_db(previous.source_json)
        source = stored.public_payload()
        symbol = item.get("symbol")
        source["reference_price_evidence"] = verify_price(report_manifest, str(symbol) if symbol else "", source)
        return (
            source,
            stored.canonical_artifact_id or previous.artifact_id,
            stored.canonical_content_hash or previous.content_hash,
            float(previous.confidence or 0.0),
            list(previous.data_gaps_json),
        )
    child_id = item.get("child_run_id")
    run_id = str(child_id) if child_id else None
    if not run_id:
        return {}, None, None, 0.0, list(item.get("data_gap") or ["holding_uzi_missing"])
    try:
        artifacts = artifacts_for(run_id, scope)
    except (OSError, ValueError, SQLAlchemyError) as exc:
        # A missing or invalid child archive is a disclosed holding gap.
        record_runtime_failure("reports.holding_artifacts", exc)
        return {}, None, None, 0.0, list(item.get("data_gap") or ["holding_uzi_unavailable"])
    return parse_child_artifacts(artifacts, item, run_id, report_manifest, verify_price)


def parse_child_artifacts(
    artifacts: Sequence[Mapping[str, Any]], item: Mapping[str, Any], run_id: str,
    report_manifest: dict[str, Any] | None, verify_price: PriceVerifier,
) -> UziSource:
    native = next(
        (row for row in reversed(artifacts) if row.get("artifact_type") == "uzi_native_analysis"),
        None,
    )
    report = next(
        (row for row in reversed(artifacts) if row.get("artifact_type") == "research_report"),
        None,
    )
    chosen = native or report or {}
    content = dict(chosen.get("content") or {})
    report_content = dict((report or {}).get("content") or {})
    score = extract_uzi_score({"source": content})
    stage = parse_report_stage(item, native, report)
    source = {
        **content,
        "uzi_overall_score": score,
        "report_allowed": report_content.get("report_allowed", content.get("report_allowed")),
        "critical_count": report_content.get("critical_count", content.get("critical_count", 0)),
        "canonical_run_id": run_id,
        "report_stage": stage,
        **({"input_preflight": item["input_preflight"]} if item.get("input_preflight") else {}),
        **({"recovery": item["recovery"]} if item.get("recovery") else {}),
        "reference_price_evidence": verify_price(report_manifest, str(item.get("symbol") or ""), content),
    }
    gaps = list(
        dict.fromkeys(
            [
                *(item.get("data_gap") or []),
                *(chosen.get("risk_flags") or []),
                *((report or {}).get("risk_flags") or []),
            ]
        )
    )
    return (
        source,
        str(chosen.get("artifact_id") or "") or None,
        (str(chosen.get("content_hash") or "") or (hashing.content_hash(content) if content else None)),
        float(chosen.get("confidence") or 0.0),
        gaps,
    )


def parse_report_stage(
    item: Mapping[str, Any], native: Mapping[str, Any] | None, report: Mapping[str, Any] | None,
) -> str:
    recovery = dict(item.get("recovery") or {})
    input_reason_codes = set(item.get("data_gap") or []) | set(recovery.get("reason_codes") or [])
    input_blocked = "input_preflight_blocked" in input_reason_codes or (
        recovery.get("kind") in {"input_integrity", "version_mismatch"}
        and "report_input" in (recovery.get("stages") or [])
    )
    if report:
        return "final_self_review"
    if native:
        return "native_analysis"
    return "input_preflight" if input_blocked else "execution"


def _canonical_payload(row: CanonicalUziAnalysis | DailyReportNode) -> dict[str, Any]:
    return {
        "run_id": row.run_id,
        "artifact_id": row.artifact_id,
        "content_hash": row.content_hash,
        "confidence": row.confidence,
    }


def _canonical_analysis(
    session: Session,
    scope: OwnerScope,
    canonical_key: str,
) -> CanonicalUziAnalysis | None:
    return session.scalar(
        select(CanonicalUziAnalysis).where(
            CanonicalUziAnalysis.tenant_id == scope.tenant_id,
            CanonicalUziAnalysis.user_id == scope.user_id,
            CanonicalUziAnalysis.canonical_key == canonical_key,
            CanonicalUziAnalysis.status == "completed",
        )
    )


def canonical_completed(session: Session, scope: OwnerScope, canonical_key: str) -> bool:
    analysis = _canonical_analysis(session, scope, canonical_key)
    if analysis is not None and analysis.run_id:
        return True
    return canonical_node(session, scope, canonical_key) is not None


def canonical_node(session: Session, scope: OwnerScope, canonical_key: str) -> DailyReportNode | None:
    return session.scalar(
        select(DailyReportNode)
        .where(
            DailyReportNode.tenant_id == scope.tenant_id,
            DailyReportNode.user_id == scope.user_id,
            DailyReportNode.node_type == "holding_uzi",
            DailyReportNode.canonical_key == canonical_key,
            DailyReportNode.status == "completed",
        )
        .order_by(DailyReportNode.created_at.desc())
        .limit(1)
    )

@dataclass(slots=True)
class ReservationBatch:
    reuse: ReusedAnalyses = field(default_factory=dict)
    owned: dict[str, str] = field(default_factory=dict)
    pending: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PublishedAnalysis:
    symbol: str
    status: str
    run_id: str | None
    artifact_id: str | None
    content_hash: str | None
    confidence: float
    source: dict[str, Any]
    gaps: list[str]
    error: str | None


def lock_analysis(session: Session, scope: OwnerScope, key: str) -> CanonicalUziAnalysis | None:
    return session.scalar(
        select(CanonicalUziAnalysis)
        .where(
            CanonicalUziAnalysis.tenant_id == scope.tenant_id,
            CanonicalUziAnalysis.user_id == scope.user_id,
            CanonicalUziAnalysis.canonical_key == key,
        )
        .with_for_update()
    )


def adopt_completed_node(
    scope: OwnerScope, key: str, symbol: str, as_of: date, pin_hash: str, node: DailyReportNode,
) -> CanonicalUziAnalysis:
    return CanonicalUziAnalysis(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        canonical_key=key,
        symbol=symbol,
        as_of_date=as_of,
        pin_set_hash=pin_hash,
        status="completed",
        run_id=node.run_id,
        artifact_id=node.artifact_id,
        content_hash=node.content_hash,
        confidence=node.confidence,
        source_json=HoldingReportSource.from_db(node.source_json).public_payload(),
        data_gaps_json=list(node.data_gaps_json),
        completed_at=node.created_at,
    )


class ReservationClock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float, /) -> None: ...


@dataclass(frozen=True, slots=True)
class CanonicalAnalysisStore:
    jobs: ReportJobStore
    read_source: SourceReader
    clock: ReservationClock
    lock: RLock = field(default_factory=RLock, init=False)

    def reserve_day(self, prepared: PreparedDay, symbols: list[str] | None) -> Reservation:
        day = prepared.day
        supported = {
            str(row["symbol"]) for row in prepared.fund.frozen["holdings"]
            if row.get("supported") and row.get("symbol")
        }
        requested = supported if symbols is None else supported.intersection(symbols)
        claims = self.reserve_bulk(
            day.scope, day.job_id, day.as_of, day.uzi_pin_hash, prepared.hashes, supported, requested,
        )
        deadline = self.clock.monotonic() + 60 * 30
        next_heartbeat = self.clock.monotonic()
        while claims.pending and self.clock.monotonic() < deadline:
            if self.clock.monotonic() >= next_heartbeat:
                control = self.jobs.heartbeat(day.job_id)
                if control != JobStatus.RUNNING.value:
                    raise JobControlRequested(control)
                self.heartbeat(day.job_id, set(claims.owned.values()))
                next_heartbeat = self.clock.monotonic() + 10.0
            self.clock.sleep(0.25)
            waiting = set(claims.pending.values())
            current = self.reserve_bulk(
                day.scope, day.job_id, day.as_of, day.uzi_pin_hash, prepared.hashes, waiting, waiting,
            )
            claims.reuse.update(current.reuse)
            claims.owned.update(current.owned)
            claims.pending = current.pending
        if claims.pending:
            raise TimeoutError(
                "canonical UZI reservation timed out: " + ",".join(sorted(claims.pending.values()))
            )
        return claims.reuse, claims.owned

    def reserve_bulk(
        self, scope: OwnerScope, job_id: str, as_of: date, pin_hash: str,
        manifest_hashes: Mapping[str, str], symbols: set[str], requested: set[str],
    ) -> ReservationBatch:
        # Lock in canonical-key order even when two jobs encountered the holdings in reverse order.
        records = sorted(
            (canonical_uzi_key(symbol, as_of, pin_hash, manifest_hashes.get(symbol, "legacy-unverified")), symbol)
            for symbol in symbols
        )
        database = self.jobs.database
        attempt = 0
        while True:
            claims = ReservationBatch()
            guard = self.lock if database.is_sqlite else nullcontext()
            try:
                with guard, database.session() as session:
                    now = datetime.now(UTC)
                    for key, symbol in records:
                        self.reserve_symbol(
                            session, scope, job_id, key, symbol, as_of, pin_hash, symbol in requested, now, claims,
                        )
                    session.flush()
            except (IntegrityError, OperationalError):
                attempt += 1
                if attempt == 8:
                    raise
                self.clock.sleep(0.05 * attempt)
            else:
                return claims

    def reserve_symbol(
        self, session: Session, scope: OwnerScope, job_id: str, key: str, symbol: str,
        as_of: date, pin_hash: str, requested: bool, now: datetime, claims: ReservationBatch,
    ) -> None:
        analysis = lock_analysis(session, scope, key)
        if analysis is None:
            node = canonical_node(session, scope, key)
            if node is not None and node.run_id:
                session.add(adopt_completed_node(scope, key, symbol, as_of, pin_hash, node))
                claims.reuse[symbol] = _canonical_payload(node)
            elif requested:
                session.add(CanonicalUziAnalysis(
                    tenant_id=scope.tenant_id, user_id=scope.user_id, canonical_key=key,
                    symbol=symbol, as_of_date=as_of, pin_set_hash=pin_hash,
                    status="reserved", producer_job_id=job_id, lease_owner=self.jobs.worker_id,
                    lease_until=now + timedelta(seconds=90),
                ))
                claims.owned[symbol] = key
            return
        if analysis.status == "completed" and analysis.run_id:
            claims.reuse[symbol] = _canonical_payload(analysis)
            return
        if not requested:
            return
        lease_until = optional_timestamp_utc(analysis.lease_until)
        if (
            analysis.producer_job_id == job_id or analysis.status == "failed"
            or lease_until is None or lease_until <= now
        ):
            analysis.status = "reserved"
            analysis.producer_job_id = job_id
            analysis.lease_owner = self.jobs.worker_id
            analysis.lease_until = now + timedelta(seconds=90)
            analysis.run_id = None
            analysis.artifact_id = None
            analysis.content_hash = None
            analysis.confidence = None
            analysis.source_json = {}
            analysis.data_gaps_json = []
            analysis.error_summary = None
            analysis.completed_at = None
            claims.owned[symbol] = key
        else:
            claims.pending[key] = symbol

    def heartbeat(self, job_id: str, canonical_keys: set[str]) -> None:
        if not canonical_keys:
            return
        with self.jobs.database.write_session() as session:
            rows = list(
                session.scalars(
                    select(CanonicalUziAnalysis).where(
                        CanonicalUziAnalysis.producer_job_id == job_id,
                        CanonicalUziAnalysis.status == "reserved",
                        CanonicalUziAnalysis.canonical_key.in_(canonical_keys),
                    )
                )
            )
            lease_until = datetime.now(UTC) + timedelta(seconds=90)
            for row in rows:
                row.lease_owner = self.jobs.worker_id
                row.lease_until = lease_until

    def publish_day(self, prepared: PreparedDay, batch: ChildBatch, owned: dict[str, str]) -> None:
        day = prepared.day
        self.publish(
            day.scope, job_id=day.job_id, owned=owned, batch=batch,
            as_of=day.as_of, pin_hash=day.uzi_pin_hash, report_manifest=prepared.manifest,
        )

    def publish(
        self,
        scope: OwnerScope,
        *,
        job_id: str,
        owned: dict[str, str],
        batch: Mapping[str, Any],
        as_of: date,
        pin_hash: str,
        report_manifest: dict[str, Any] | None = None,
    ) -> None:
        if not owned:
            return
        self.heartbeat(job_id, set(owned.values()))
        items = parse_batch_items(batch)
        results = {
            key: self.extract_result(
                scope, symbol, items.get(symbol, {"symbol": symbol, "status": "failed"}), report_manifest,
            )
            for symbol, key in owned.items()
        }
        with self.jobs.database.session() as session:
            now = datetime.now(UTC)
            for key, result in results.items():
                analysis = lock_analysis(session, scope, key)
                if analysis is None or analysis.status != "reserved" or analysis.producer_job_id != job_id:
                    continue
                analysis.symbol = result.symbol
                analysis.as_of_date = as_of
                analysis.pin_set_hash = pin_hash
                analysis.status = result.status
                analysis.run_id = result.run_id
                analysis.artifact_id = result.artifact_id
                analysis.content_hash = result.content_hash
                analysis.confidence = result.confidence
                analysis.source_json = result.source
                analysis.data_gaps_json = result.gaps
                analysis.error_summary = result.error
                analysis.lease_owner = None
                analysis.lease_until = None
                analysis.completed_at = now

    def extract_result(
        self, scope: OwnerScope, symbol: str, item: Mapping[str, Any], report_manifest: dict[str, Any] | None,
    ) -> PublishedAnalysis:
        source, artifact_id, content_hash, confidence, gaps = self.read_source(
            scope, item, previous=None, report_manifest=report_manifest,
        )
        completed = bool(item.get("report_available")) and extract_uzi_score(source) is not None
        status = "completed" if completed else "failed"
        child_id = item.get("child_run_id")
        return PublishedAnalysis(
            symbol=symbol, status=status, run_id=str(child_id) if child_id else None,
            artifact_id=artifact_id, content_hash=content_hash, confidence=confidence,
            source=slim_holding_uzi_source(source) if can_slim_holding_uzi_source(status, source) else source,
            gaps=gaps, error=None if completed else str(item.get("error") or item.get("status") or "failed"),
        )


def parse_batch_items(batch: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {str(item.get("symbol") or ""): dict(item) for item in batch.get("holdings") or []}
