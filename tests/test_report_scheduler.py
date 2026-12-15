from datetime import UTC, date, datetime
from threading import Event
from unittest.mock import Mock, patch

import pytest

from research_system.strategies.contracts import BacktestMode
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.jobs.scheduler import ReportScheduler
from research_system.strategies.service import OwnerScope
from tests import test_report_orchestration as fixtures


def test_single_rejection_does_not_discard_sibling_assignments(caplog: pytest.LogCaptureFixture) -> None:
    case = fixtures.ReportOrchestrationTests()
    case.setUp()
    try:
        assignments = [
            case.strategies.create_assignment(
                case.owner, strategy_id=case.strategy_id, fund_code=code, fund_name=code,
                mode=BacktestMode.FUND_ONLY, schedule={"enabled": True, "local_time": "16:30"},
            )
            for code in ("110011", "000001")
        ]
        scheduler = ReportScheduler(case.database, Event())
        submit = Mock(side_effect=[StrategyDomainError("not_available", "private detail"), {"id": "second"}])
        assert scheduler.run_due_schedules(datetime(2026, 8, 3, 8, 29, tzinfo=UTC), submit) == []
        assert scheduler.run_due_schedules(datetime(2026, 8, 3, 8, 30, tzinfo=UTC), submit) == ["second"]
        assert {call.kwargs["assignment_id"] for call in submit.call_args_list} == {a["id"] for a in assignments}
        for call in submit.call_args_list:
            assert call.args == (OwnerScope("tenant-a", "user-a", "strategy_scheduler"),)
            assert call.kwargs["start_date"] == call.kwargs["end_date"] == date(2026, 8, 3)
            assert call.kwargs["manual"] is False
        assert "reports.scheduled_assignment failed" in caplog.text
        assert "private detail" not in caplog.text
    finally:
        case.tearDown()


def test_each_tick_recovers_expired_jobs_before_submitting() -> None:
    stopped = Event()
    scheduler = ReportScheduler(Mock(), stopped)
    order: list[str] = []

    def recover() -> None:
        order.append("recover")

    def submit() -> list[str]:
        order.append("submit")
        stopped.set()
        return ["job"]


    with patch.object(stopped, "wait", side_effect=lambda seconds: stopped.is_set()):
        scheduler.run_loop(recover, submit)
    assert order == ["recover", "submit"]
