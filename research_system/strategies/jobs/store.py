"""Persistence and exclusive worker leases for daily reports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.timeutil import optional_timestamp_utc
from research_system.contracts.report_jobs import ReportJobProgress, ReportJobRequest
from research_system.strategies.contracts import JobStatus
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import JobAttempt, OrchestrationJob
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope


@dataclass(frozen=True, slots=True)
class ReportJobStore:
    database: StrategyDatabase
    repository: StrategyRepository
    worker_id: str

    def claim_job(
        self,
        job_id: str,
        attempt_id: str,
    ) -> tuple[ReportJobRequest, ReportJobProgress] | None:
        now = datetime.now(UTC)
        with self.database.session() as session:
            query = select(OrchestrationJob).where(OrchestrationJob.id == job_id)
            if not self.database.is_sqlite:
                query = query.with_for_update(skip_locked=True)
            job = session.scalar(query)
            attempt = session.get(JobAttempt, attempt_id)
            if job is None or attempt is None:
                return None
            lease_until = optional_timestamp_utc(job.lease_until)
            if (
                job.lease_owner
                and job.lease_owner != self.worker_id
                and lease_until is not None
                and lease_until > now
            ):
                return None
            if job.status not in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}:
                return None
            job.status = JobStatus.RUNNING.value
            job.lease_owner = self.worker_id
            job.lease_until = now + timedelta(seconds=60)
            attempt.status = JobStatus.RUNNING.value
            return ReportJobRequest.from_db(job.request_json), ReportJobProgress.from_db(job.progress_json)

    def heartbeat(self, job_id: str) -> str:
        with self.database.write_session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is None or job.cancel_requested:
                return JobStatus.CANCELLED.value
            if job.pause_requested:
                return JobStatus.PAUSED.value
            if job.lease_owner not in {None, self.worker_id}:
                lease_until = optional_timestamp_utc(job.lease_until)
                if lease_until is not None and lease_until > datetime.now(UTC):
                    return JobStatus.CANCELLED.value
            job.lease_owner = self.worker_id
            job.lease_until = datetime.now(UTC) + timedelta(seconds=60)
            return JobStatus.RUNNING.value

    def settle_control_request(self, job_id: str, attempt_id: str, status: str) -> None:
        with self.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            attempt = session.get(JobAttempt, attempt_id)
            if job is not None:
                job.status = status
                job.lease_owner = None
                job.lease_until = None
                if status == JobStatus.CANCELLED.value:
                    job.completed_at = datetime.now(UTC)
            if attempt is not None:
                attempt.status = status
                if status in {JobStatus.PAUSED.value, JobStatus.CANCELLED.value}:
                    attempt.completed_at = datetime.now(UTC)

    def job_scope(self, job_id: str) -> OwnerScope:
        with self.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is None:
                raise StrategyDomainError("report_job_not_found", "日报任务不存在", status_code=404)
            return OwnerScope(job.tenant_id, job.user_id, "report_job_worker")

    def require_job(self, session: Session, scope: OwnerScope, job_id: str) -> OrchestrationJob:
        job = self.repository.get_job(
            session,
            job_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if job is None:
            raise StrategyDomainError("report_job_not_found", "日报任务不存在", status_code=404)
        return job

    def new_attempt(
        self,
        session: Session,
        job: OrchestrationJob,
        progress: ReportJobProgress,
        *,
        selected_nodes: list[str],
    ) -> JobAttempt:
        attempts = self.repository.list_attempts(session, job.id)
        history = progress.retry_history
        if attempts:
            previous = attempts[-1]
            if previous.error_summary == "worker_lease_expired":
                history.append({"attempt_id": previous.id, "failure_reason_code": "worker_lease_expired"})
            for error in progress.errors:
                history.append({
                    "attempt_id": previous.id, "as_of_date": error.as_of_date,
                    "failure_reason_code": error.failure_reason_code or error.type,
                })
        progress.retry_history = history
        job.progress_json = progress.to_db()
        attempt = JobAttempt(
            job_id=job.id,
            parent_attempt_id=attempts[-1].id if attempts else None,
            attempt_number=len(attempts) + 1,
            selected_nodes_json=selected_nodes,
            status=JobStatus.QUEUED.value,
        )
        session.add(attempt)
        session.flush()
        return attempt

    def job_payload(self, session: Session, row: OrchestrationJob) -> dict[str, object]:
        return self.serialize_job(
            session, row,
            ReportJobRequest.from_db(row.request_json),
            ReportJobProgress.from_db(row.progress_json),
        )

    def serialize_job(
        self, session: Session, row: OrchestrationJob,
        request: ReportJobRequest, progress: ReportJobProgress,
    ) -> dict[str, object]:
        return {
            "id": row.id,
            "job_type": row.job_type,
            "status": row.status,
            "request": request.public_payload(),
            "progress": progress.public_payload(),
            "pause_requested": row.pause_requested,
            "cancel_requested": row.cancel_requested,
            "error_summary": row.error_summary,
            "attempts": [self.attempt_payload(value) for value in self.repository.list_attempts(session, row.id)],
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "completed_at": row.completed_at,
        }

    @staticmethod
    def attempt_payload(row: JobAttempt) -> dict[str, object]:
        return {
            "id": row.id,
            "attempt_number": row.attempt_number,
            "parent_attempt_id": row.parent_attempt_id,
            "selected_nodes": row.selected_nodes_json,
            "status": row.status,
            "artifact_refs": row.artifact_refs_json,
            "error_summary": row.error_summary,
            "started_at": row.started_at,
            "completed_at": row.completed_at,
        }
