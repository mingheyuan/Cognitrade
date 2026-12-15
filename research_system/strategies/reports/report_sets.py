"""Persist the daily revision, fund evidence and immutable links to each holding."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from research_system.common import hashing
from research_system.common.numbers import first_float
from research_system.common.timeutil import parse_optional_date, timestamp_utc, utc_now
from research_system.contracts.report_sources import HoldingReportSource
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.strategies.contracts import (
    ReportSetStatus,
    StrategyDocument,
    parse_strategy_document,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.factors import extract_uzi_score
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    EvidenceObservation,
    StrategyAssignment,
    StrategyVersion,
)
from research_system.strategies.reports.canonical import (
    SourceReader,
    can_slim_holding_uzi_source,
    canonical_node,
    canonical_uzi_key,
    slim_holding_uzi_source,
)
from research_system.strategies.reports.effective_date import report_effective_date
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope


def parse_evidence_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        iso_time = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(iso_time)
    except ValueError:
        # Historical disclosures can omit a usable publication timestamp.
        return None
    return timestamp_utc(parsed)


def report_pin_hash(document: StrategyDocument) -> str:
    return hashing.content_hash(
        {
            "pins": document.pins.model_dump(mode="json"),
            "research_profile": document.report_inputs.research_profile,
            "top_n": document.report_inputs.top_n,
        }
    )


def parse_availability(payload: Mapping[str, Any]) -> tuple[datetime, datetime, datetime | None]:
    availability = dict(payload.get("availability") or {})
    first_seen = parse_evidence_time(availability.get("first_seen_at")) or utc_now()
    retrieved = parse_evidence_time(availability.get("retrieved_at")) or first_seen
    return first_seen, retrieved, parse_evidence_time(availability.get("published_at"))


def record_fund_evidence(
    session: Session,
    fund_code: str,
    artifact_id: str | None,
    fund_payload: Mapping[str, Any],
    content_hash: str,
) -> None:
    first_seen, retrieved, published = parse_availability(fund_payload)
    source = f"fund_snapshot:{artifact_id or content_hash}"
    existing = session.scalar(
        select(EvidenceObservation).where(
            EvidenceObservation.source == source,
            EvidenceObservation.content_hash == content_hash,
        )
    )
    if existing is None:
        session.add(
            EvidenceObservation(
                subject_type="fund",
                subject_code=fund_code,
                source=source,
                event_date=parse_optional_date(fund_payload.get("as_of")),
                published_at=published,
                first_seen_at=first_seen,
                retrieved_at=retrieved,
                content_hash=content_hash,
                artifact_id=artifact_id,
                metadata_json={"point_in_time_verified": fund_payload.get("point_in_time_verified")},
            )
        )


def build_fund_node(
    report_set: DailyReportSet,
    fund_payload: Mapping[str, Any],
    content_hash: str,
) -> DailyReportNode:
    return DailyReportNode(
        tenant_id=report_set.tenant_id,
        user_id=report_set.user_id,
        report_set_id=report_set.id,
        node_type="fund_report",
        subject_code=report_set.fund_code,
        subject_name=report_set.fund_name,
        canonical_key=f"fund:{report_set.fund_code}:{report_set.as_of_date.isoformat()}:{report_set.pin_set_hash}",
        status="completed" if not report_set.data_gaps_json else "blocked",
        run_id=report_set.source_run_id,
        artifact_id=report_set.source_artifact_id,
        input_hash=hashing.content_hash(
            {
                "source_artifact_id": report_set.source_artifact_id,
                "as_of": report_set.as_of_date.isoformat(),
                "fund_bundle_hash": fund_payload.get("fund_bundle_manifest_hash"),
            }
        ),
        content_hash=content_hash,
        confidence=1.0 if not report_set.data_gaps_json else 0.0,
        data_gaps_json=list(report_set.data_gaps_json),
        source_json=HoldingReportSource.model_validate(fund_payload).to_db(),
    )


def report_failed_symbols(session: Session, report_set_id: str) -> list[str]:
    nodes = list(
        session.scalars(
            select(DailyReportNode).where(
                DailyReportNode.report_set_id == report_set_id,
                DailyReportNode.node_type == "holding_uzi",
                DailyReportNode.status != "completed",
            )
        )
    )
    return sorted({node.subject_code for node in nodes if HoldingReportSource.from_db(node.source_json).supported})


def node_payload(row: DailyReportNode) -> dict[str, object]:
    return {
        "id": row.id,
        "node_type": row.node_type,
        "subject_code": row.subject_code,
        "subject_name": row.subject_name,
        "rank": row.rank,
        "disclosed_weight_pct": row.disclosed_weight_pct,
        "effective_weight_pct": row.effective_weight_pct,
        "canonical_key": row.canonical_key,
        "status": row.status,
        "run_id": row.run_id,
        "artifact_id": row.artifact_id,
        "content_hash": row.content_hash,
        "confidence": row.confidence,
        "data_gaps": row.data_gaps_json,
        "source": HoldingReportSource.from_db(row.source_json).public_payload(),
    }


def weight_coverage(holdings: Sequence[DailyReportNode]) -> float | None:
    weights: list[float] = []
    completed: list[float] = []
    for node in holdings:
        weight = node.effective_weight_pct
        if weight is not None and weight >= 0:
            weights.append(weight)
            if node.status == "completed":
                completed.append(weight)
        else:
            return None
    total = sum(weights)
    return sum(completed) / total if total > 0 else None


@dataclass(frozen=True, slots=True)
class CompletedBatch:
    batch_id: object
    holdings: Sequence[Mapping[str, Any]]
    gaps: Sequence[str]

    @classmethod
    def parse_batch(cls, batch: Mapping[str, Any]) -> CompletedBatch:
        return cls(batch.get("batch_id"), batch.get("holdings") or [], batch.get("data_gap") or [])


def settle_report(
    report_set: DailyReportSet,
    nodes: Sequence[DailyReportNode],
    *,
    batch_id: object,
    batch_gaps: Sequence[str],
    failed_symbols: Sequence[str],
) -> None:
    holdings = [node for node in nodes if node.node_type == "holding_uzi"]
    count = sum(node.status == "completed" for node in holdings)
    count_coverage = count / max(1, report_set.max_top_n)
    weight = weight_coverage(holdings)
    coverage = min(count_coverage, weight) if weight is not None else count_coverage
    gaps = [*report_set.data_gaps_json, *batch_gaps]
    if failed_symbols:
        gaps.append("holding_uzi_incomplete")
    report_set.count_coverage = min(1.0, count_coverage)
    report_set.weight_coverage = min(1.0, weight) if weight is not None else None
    report_set.coverage = min(1.0, coverage)
    report_set.data_gaps_json = list(dict.fromkeys(gaps))
    report_set.status = ReportSetStatus.FINAL_PARTIAL.value if gaps else ReportSetStatus.FINAL.value
    report_set.source_hash = hashing.content_hash(
        {
            "fund_artifact": report_set.source_artifact_id,
            "batch_id": batch_id,
            "nodes": [{"id": node.id, "content_hash": node.content_hash, "status": node.status} for node in nodes],
            "revision": report_set.revision,
        }
    )
    report_set.finalized_at = utc_now()


@dataclass(frozen=True, slots=True)
class HoldingLink:
    item: Mapping[str, Any]
    symbol: str
    key: str
    artifact_id: str | None
    content_hash: str | None
    source: dict[str, Any]
    confidence: float
    gaps: list[str]

    def parse_source_refs(self, report: DailyReportSet, run_id: str | None) -> list[dict[str, object]]:
        refs: list[dict[str, object]] = []
        if self.artifact_id:
            refs.append({"type": "artifact", "id": self.artifact_id, "content_hash": self.content_hash})
        if run_id:
            refs.append({"type": "run", "locator": run_id})
        if report.source_artifact_id:
            refs.append(
                {"type": "artifact", "id": report.source_artifact_id, "locator": str(report.source_run_id or "")}
            )
        return refs

    def build_node(
        self,
        scope: OwnerScope,
        report_set_id: str,
        context_id: str,
        as_of: date,
        pin_hash: str,
    ) -> DailyReportNode:
        item = self.item
        status = (
            "completed"
            if item.get("report_available") and extract_uzi_score(self.source) is not None
            else str(item.get("status") or "failed")
        )
        stored = (
            slim_holding_uzi_source(self.source)
            if can_slim_holding_uzi_source(status, self.source)
            else self.source
        )
        rank = first_float(item.get("rank"))
        disclosed = first_float(item.get("fund_weight_pct"))
        effective = disclosed if disclosed is not None else first_float(item.get("target_security_weight_pct"))
        return DailyReportNode(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            report_set_id=report_set_id,
            node_type="holding_uzi",
            subject_code=self.symbol,
            subject_name=str(item.get("name") or self.symbol),
            rank=int(rank) if rank is not None else None,
            disclosed_weight_pct=disclosed,
            effective_weight_pct=effective,
            canonical_key=self.key,
            status=status,
            run_id=str(item["child_run_id"]) if item.get("child_run_id") else None,
            artifact_id=context_id,
            input_hash=hashing.content_hash(
                {
                    "symbol": self.symbol,
                    "as_of": as_of.isoformat(),
                    "uzi_pin_set_hash": pin_hash,
                }
            ),
            content_hash=self.content_hash,
            confidence=self.confidence,
            data_gaps_json=self.gaps,
            source_json=HoldingReportSource.model_validate(
                {
                    **stored,
                    "supported": bool(item.get("supported")),
                    "canonical_reused": bool(item.get("canonical_reused")),
                    "canonical_artifact_id": self.artifact_id,
                    "canonical_content_hash": self.content_hash,
                    "context_link_artifact_id": context_id,
                }
            ).to_db(),
        )


@dataclass(frozen=True, slots=True)
class ReportSetStore:
    database: StrategyDatabase
    repository: StrategyRepository
    workspace_root: Path
    read_source: SourceReader

    def begin_report_set(
        self,
        scope: OwnerScope,
        *,
        assignment: StrategyAssignment,
        version: StrategyVersion,
        as_of: date,
        pin_hash: str,
        source_run_id: str | None,
        source_artifact_id: str | None,
        fund_payload: dict[str, Any],
        top_n: int,
        initial_gaps: list[str],
        effective_date_policy: str,
    ) -> str:
        with self.database.session() as session:
            latest_revision = session.scalar(
                select(func.max(DailyReportSet.revision)).where(
                    DailyReportSet.tenant_id == scope.tenant_id,
                    DailyReportSet.user_id == scope.user_id,
                    DailyReportSet.fund_code == assignment.fund_code,
                    DailyReportSet.as_of_date == as_of,
                    DailyReportSet.pin_set_hash == pin_hash,
                )
            )
            revision = 1 if latest_revision is None else latest_revision + 1
            report_set = DailyReportSet(
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                assignment_id=assignment.id,
                fund_code=assignment.fund_code,
                fund_name=assignment.fund_name
                or (str(fund_payload["fund_name"]) if fund_payload.get("fund_name") else None),
                as_of_date=as_of,
                effective_date=report_effective_date(
                    assignment=assignment,
                    version=version,
                    as_of=as_of,
                    revision=revision,
                    effective_date_policy=effective_date_policy,
                ),
                pin_set_hash=pin_hash,
                revision=revision,
                status=ReportSetStatus.BUILDING.value,
                max_top_n=top_n,
                source_run_id=source_run_id,
                source_artifact_id=source_artifact_id,
                data_gaps_json=list(initial_gaps),
            )
            session.add(report_set)
            session.flush()
            content_hash = hashing.content_hash(fund_payload)
            session.add(build_fund_node(report_set, fund_payload, content_hash))
            record_fund_evidence(session, assignment.fund_code, source_artifact_id, fund_payload, content_hash)
            return report_set.id

    def create_blocked_report(
        self,
        scope: OwnerScope,
        *,
        assignment: StrategyAssignment,
        version: StrategyVersion,
        as_of: date,
        reason: str,
        pin_hash: str,
        effective_date_policy: str,
    ) -> str:
        report_set_id = self.begin_report_set(
            scope,
            assignment=assignment,
            version=version,
            as_of=as_of,
            pin_hash=pin_hash,
            source_run_id="unavailable",
            source_artifact_id=None,
            fund_payload={
                "fund_code": assignment.fund_code,
                "fund_name": assignment.fund_name,
                "report_allowed": False,
                "critical_count": 1,
                "point_in_time_verified": False,
            },
            top_n=int(parse_strategy_document(version.document_json).report_inputs.top_n),
            initial_gaps=[reason, "point_in_time_unverified"],
            effective_date_policy=effective_date_policy,
        )
        self.mark_blocked(report_set_id, reason=reason)
        return report_set_id

    def mark_blocked(self, report_set_id: str, *, reason: str) -> None:
        with self.database.session() as session:
            report_set = session.get(DailyReportSet, report_set_id)
            if report_set is None:
                return
            report_set.status = ReportSetStatus.BLOCKED.value
            report_set.coverage = 0.0
            report_set.count_coverage = 0.0
            report_set.weight_coverage = 0.0
            report_set.data_gaps_json = list(dict.fromkeys([*report_set.data_gaps_json, reason]))
            report_set.source_hash = hashing.content_hash(
                {"report_set_id": report_set.id, "reason": reason, "revision": report_set.revision}
            )
            report_set.finalized_at = utc_now()

    def finalize_report_set(
        self,
        scope: OwnerScope,
        *,
        report_set_id: str,
        batch: Mapping[str, Any],
        frozen: dict[str, Any],
        pin_hash: str,
        as_of: date,
        manifest_hashes: dict[str, str] | None = None,
        report_manifest: dict[str, Any] | None = None,
    ) -> list[str]:
        failed_symbols: list[str] = []
        with self.database.session() as session:
            report_set = session.scalar(
                select(DailyReportSet).where(DailyReportSet.id == report_set_id).with_for_update()
            )
            if report_set is None:
                raise StrategyDomainError("daily_report_set_not_found", "日报构建记录丢失", status_code=500)
            if report_set.status != ReportSetStatus.BUILDING.value:
                return report_failed_symbols(session, report_set.id)
            result = CompletedBatch.parse_batch(batch)
            for item in result.holdings:
                link = self.parse_holding_link(
                    session, scope, item, as_of, pin_hash, manifest_hashes, report_manifest
                )
                context = self.create_context_link(scope, report_set, link)
                node = link.build_node(scope, report_set.id, context.artifact_id, as_of, pin_hash)
                if node.status != "completed" and item.get("supported"):
                    failed_symbols.append(link.symbol)
                session.add(node)
            session.flush()
            settle_report(
                report_set,
                self.repository.list_report_nodes(session, report_set.id),
                batch_id=result.batch_id,
                batch_gaps=result.gaps,
                failed_symbols=failed_symbols,
            )
        return sorted(set(failed_symbols))

    def parse_holding_link(
        self,
        session: Session,
        scope: OwnerScope,
        item: Mapping[str, Any],
        as_of: date,
        pin_hash: str,
        manifest_hashes: Mapping[str, str] | None,
        report_manifest: dict[str, Any] | None,
    ) -> HoldingLink:
        symbol = str(item.get("symbol") or "")
        if manifest_hashes is not None and symbol in manifest_hashes:
            key = canonical_uzi_key(symbol, as_of, pin_hash, manifest_hashes[symbol])
        else:
            key = canonical_uzi_key(symbol, as_of, pin_hash)
        previous = canonical_node(session, scope, key)
        source, artifact_id, digest, confidence, gaps = self.read_source(
            scope,
            item,
            previous=previous,
            report_manifest=report_manifest,
        )
        return HoldingLink(item, symbol, key, artifact_id, digest, source, confidence, gaps)

    def create_context_link(
        self,
        scope: OwnerScope,
        report_set: DailyReportSet,
        link: HoldingLink,
    ) -> ArtifactRecord:
        board = ArtifactBoard(self.workspace_root / "strategy_reports" / report_set.id / "artifact_board.jsonl")
        item = link.item
        run_id = item.get("child_run_id") or link.source.get("canonical_run_id")
        canonical_run_id = str(run_id) if run_id else None
        return board.add(
            ArtifactRecord(
                artifact_type="fund_holding_stock_report_link",
                schema_version="1",
                run_id=report_set.id,
                thread_id=f"daily-report:{report_set.id}",
                request_id=report_set.id,
                user_id=scope.user_id,
                tenant_id=scope.tenant_id,
                producer=ArtifactProducer(
                    executor="strategy_report_orchestrator",
                    capability="finance.strategy.daily_report.link_holding_uzi",
                    node_id=f"holding-link-{link.symbol}",
                    domain_id="finance_ashare",
                ),
                content={
                    "report_set_id": report_set.id,
                    "report_revision": report_set.revision,
                    "fund_code": report_set.fund_code,
                    "fund_name": report_set.fund_name,
                    "as_of_date": report_set.as_of_date.isoformat(),
                    "symbol": link.symbol,
                    "name": item.get("name"),
                    "rank": item.get("rank"),
                    "disclosed_weight_pct": item.get("fund_weight_pct"),
                    "effective_weight_pct": item.get(
                        "fund_weight_pct",
                        item.get("target_security_weight_pct"),
                    ),
                    "canonical_key": link.key,
                    "canonical_run_id": canonical_run_id,
                    "canonical_artifact_id": link.artifact_id,
                    "canonical_content_hash": link.content_hash,
                },
                source_refs=link.parse_source_refs(report_set, canonical_run_id),
                confidence=max(0.0, min(1.0, float(link.confidence))),
                risk_flags=list(link.gaps),
                metadata={"immutable": True, "canonical_reused": bool(item.get("canonical_reused"))},
            )
        )

    def report_payload(self, session: Session, row: DailyReportSet, *, detail: bool = False) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": row.id,
            "assignment_id": row.assignment_id,
            "fund_code": row.fund_code,
            "fund_name": row.fund_name,
            "as_of_date": row.as_of_date,
            "effective_date": row.effective_date,
            "pin_set_hash": row.pin_set_hash,
            "revision": row.revision,
            "status": row.status,
            "max_top_n": row.max_top_n,
            "count_coverage": row.count_coverage,
            "weight_coverage": row.weight_coverage,
            "coverage": row.coverage,
            "source_hash": row.source_hash,
            "source_run_id": row.source_run_id,
            "source_artifact_id": row.source_artifact_id,
            "data_gaps": row.data_gaps_json,
            "finalized_at": row.finalized_at,
            "created_at": row.created_at,
        }
        if detail:
            payload["nodes"] = [node_payload(node) for node in self.repository.list_report_nodes(session, row.id)]
        return payload
