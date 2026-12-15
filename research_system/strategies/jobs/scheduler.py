"""Generate due daily reports outside the database read transaction."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from threading import Event
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import select

from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import StrategyAssignment
from research_system.strategies.service import OwnerScope
from research_system.strategies.trading_calendar import is_trading_day


class ScheduledSubmission(Protocol):
    def __call__(
        self, scope: OwnerScope, *, assignment_id: str, start_date: date, end_date: date, manual: bool,
    ) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class ReportScheduler:
    database: StrategyDatabase
    stopped: Event

    def due_assignments(self, current: datetime) -> list[tuple[OwnerScope, str]]:
        query = select(StrategyAssignment).where(
            StrategyAssignment.enabled.is_(True),
            StrategyAssignment.paused.is_(False),
        )
        due: list[tuple[OwnerScope, str]] = []
        with self.database.session() as session:
            for assignment in session.scalars(query):
                schedule = assignment.schedule_json
                if not schedule.get("enabled"):
                    continue
                local_time = str(schedule.get("local_time") or "16:30")
                if current.strftime("%H:%M") >= local_time:
                    owner = OwnerScope(assignment.tenant_id, assignment.user_id, "strategy_scheduler")
                    due.append((owner, assignment.id))
        return due

    def run_due_schedules(self, now: datetime | None, submit: ScheduledSubmission) -> list[str]:
        timezone = ZoneInfo("Asia/Shanghai")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone)
        else:
            current = current.astimezone(timezone)
        today = current.date()
        if not is_trading_day(today):
            return []
        created: list[str] = []
        for scope, assignment_id in self.due_assignments(current):
            try:
                payload = submit(scope, assignment_id=assignment_id, start_date=today, end_date=today, manual=False)
            except StrategyDomainError as exc:
                # One assignment may have been disabled since the read transaction closed.
                record_runtime_failure("reports.scheduled_assignment", exc)
            else:
                created.append(str(payload["id"]))
        return created

    def run_loop(self, recover: Callable[[], None], run_due: Callable[[], list[str]]) -> None:
        while not self.stopped.wait(30.0):
            try:
                recover()
                run_due()
            except Exception as exc:  # noqa: BLE001 - Keep the background scheduler alive after a failed tick.
                record_runtime_failure("reports.schedule", exc)
