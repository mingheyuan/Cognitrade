"""Failure isolation for the report scheduler, graph, external providers and telemetry."""

from __future__ import annotations

import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.runtime import event_store
from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.core.tool_registry import CoreToolRegistry
from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner
from research_system.runtime.providers.errors import LLMUnavailableError
from research_system.schemas.execution_graph import ExecutionNode
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.orchestration import ReportOrchestrationService
from research_system.strategies.service import OwnerScope


@pytest.fixture
def reports(tmp_path: Path) -> Iterator[ReportOrchestrationService]:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    service = ReportOrchestrationService(
        database,
        run_service=Mock(),
        holding_report_service=Mock(),
        workspace_root=tmp_path,
        start_scheduler=False,
    )
    try:
        yield service
    finally:
        service.close()
        database.close()


def test_concurrent_failure_logs_count_each_event_without_secrets(caplog: pytest.LogCaptureFixture) -> None:
    def record(index: int) -> None:
        try:
            raise OSError(f"private-provider-token-{index}")
        except OSError as exc:
            event_store.record_runtime_failure("test.emit", exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(12)))
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("test.emit ")]
    counts = sorted(int(n) for text in messages for n in re.findall(r"count=(\d+)", text))
    assert len(counts) == 12
    assert counts == list(range(counts[0], counts[0] + 12))
    assert all("type=OSError" in text and "frames=record:" in text for text in messages)
    assert "private-provider-token" not in caplog.text


def test_scheduler_logs_failed_tick_and_runs_again(
    reports: ReportOrchestrationService, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch.object(reports._scheduler_stop, "wait", side_effect=[False, False, True]),
        patch.object(reports, "run_due_schedules", side_effect=[OSError("offline"), None]) as tick,
    ):
        reports._schedule_loop()
    assert tick.call_count == 2
    assert "reports.schedule failed type=OSError count=" in caplog.text


def test_first_heartbeat_failure_is_raised_after_child_exit(
    reports: ReportOrchestrationService, caplog: pytest.LogCaptureFixture
) -> None:
    initial = OSError("heartbeat unavailable")
    child = reports.holding_report_service
    child.detail.return_value = {"status": "cancelled", "holdings": []}
    with (
        patch.object(reports, "_heartbeat", side_effect=initial),
        patch.object(reports, "_heartbeat_canonical", side_effect=OSError("lease unavailable")),
        patch.object(reports, "_record_batch_execution_progress") as progress,
        pytest.raises(OSError) as error,
    ):
        reports._wait_batch("test-batch", OwnerScope("tenant", "user", "actor"), job_id="test-job")
    assert error.value is initial
    child.cancel.assert_called_once()
    child.detail.assert_called_once()
    progress.assert_called_once()
    assert "reports.heartbeat failed" in caplog.text
    assert "reports.canonical_heartbeat failed" in caplog.text


def test_optional_provider_errors_are_visible_and_strict_calls_propagate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = Mock(available=True)
    failure = LLMUnavailableError("private request")
    provider.complete.side_effect = failure
    agent = MainAgent(settings=Mock(), run_store=Mock(), memory_store=Mock(), llm_provider=provider)
    assert agent.observe_graph_progress({"phase": "delivery"}) is None
    assert agent.compose_research_synthesis(request="summary", report={}) is None
    with pytest.raises(LLMUnavailableError) as caught:
        agent.compose_research_synthesis(request="summary", report={}, raise_on_error=True)
    assert caught.value is failure
    assert "agent.progress failed" in caplog.text
    assert "agent.synthesis failed" in caplog.text
    assert "private request" not in caplog.text


def test_missing_tool_and_broken_progress_observer_are_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner = ExecutionGraphRunner(
        registry=Mock(spec=DomainPackRegistry),
        run_root=tmp_path,
        tool_registry=CoreToolRegistry(),
        progress_observer=Mock(side_effect=OSError("offline")),
    )
    node = ExecutionNode(
        node_id="research", node_kind="subagent", executor="pack", capability="read",
        tools=["missing.pack.tool"],
    )
    assert not runner._node_requires_approval(node)
    assert runner._observe_main_agent_progress({"phase": "delivery"}) is None
    assert "graph.tool_definition failed type=CoreToolError" in caplog.text
    assert "graph.progress_observer failed type=OSError" in caplog.text


def test_telemetry_preserves_cancellation_and_restores_scope(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tracer = Mock()
    tracer.start_span.side_effect = RuntimeError("private exporter endpoint")
    monkeypatch.setattr(event_store, "_TELEMETRY", {"tracer": tracer, "logger": Mock()})
    with pytest.raises(KeyboardInterrupt), event_store.telemetry_span("test") as result:
        raise KeyboardInterrupt
    assert result["outcome"] == "failed"
    assert result["error_type"] == "KeyboardInterrupt"
    assert "telemetry.start_span failed" in caplog.text
    assert "private exporter endpoint" not in caplog.text
    with event_store.telemetry_span("next") as following:
        assert "error_type" not in following
    assert following["outcome"] == "completed"


def test_malformed_token_metadata_is_logged_as_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(event_store, "_TELEMETRY", {"logger": Mock()})
    result: dict[str, object] = {}
    event_store.record_codex_usage({"usage": {"total": "unavailable"}}, result)
    assert result == {"usage_state": "unknown"}
    assert "telemetry.token_usage failed" in caplog.text
