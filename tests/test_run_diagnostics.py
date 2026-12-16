"""Run progress combines event status and persisted node state independently."""

from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.runtime import append_jsonl


def test_latest_event_updates_steps_without_rewriting_usage(tmp_path: Path) -> None:
    runs = object.__new__(AgentOSRunService)
    agent = Mock()
    runs.agent_os = agent
    runs._fund_holding_reports = None
    agent.run_store.load_run_paths.return_value.root = tmp_path
    agent.count_artifacts.return_value = 2
    agent.inspect_run.return_value = {
        "mode": "graph",
        "snapshot": {
            "run_id": "r",
            "request_id": "q",
            "thread_id": "t",
            "graph": {
                "domain_id": "domain",
                "objective": "review",
                "graph_id": "g",
                "nodes": [
                    {
                        "node_id": "node",
                        "node_kind": "subagent",
                        "executor": "review",
                        "capability": "finance.review",
                    }
                ],
            },
            "node_states": {"node": {"node_id": "node", "status": "running"}},
        },
    }
    events: list[dict[str, object]] = [
        {"event_type": "graph_node_started"},
        {"event_type": "agent_progress", "progress_percent": 30},
        {
            "event_type": "agent_progress",
            "progress_percent": 80,
            "stage_phase": "review",
        },
        {"event_type": "graph_node_completed"},
    ]
    for event in events:
        append_jsonl(tmp_path / "execution_events.jsonl", {"node_id": "node", **event})
    steps = runs.steps("r")
    (step,) = cast(list[dict[str, object]], steps["steps"])
    assert step["status"] == "completed"
    assert step["stage_phase"] == "review"
    assert step["progress_percent"] == 80
    assert steps["step_counts"] == {
        "total": 1,
        "active": 0,
        "completed": 1,
        "pending": 0,
    }
    metrics = runs.metrics("r")
    assert metrics["node_status_counts"] == {"running": 1}
    assert cast(dict[str, int], metrics["event_type_counts"])["agent_progress"] == 2


@pytest.mark.parametrize("status", ["failed", "completed", "running"])
def test_turn_overrides_core_status_and_preserves_task_type(status: str) -> None:
    agent = Mock()
    runs = object.__new__(AgentOSRunService)
    runs.agent_os = agent
    runs._fund_holding_reports = None
    agent.inspect_run.return_value = {
        "mode": "core",
        "snapshot": {
            "run_id": "r",
            "request_id": "q",
            "thread_id": "t",
            "status": "paused",
        },
        "turn": {"turn_id": "step", "task_type": "research", "status": status},
    }
    steps = runs.steps("r")
    (first,) = cast(list[dict[str, object]], steps["steps"])
    assert steps["status"] == first["status"] == status
    assert first["task_type"] == "research"
    assert cast(dict[str, int], steps["step_counts"])["active"] == int(
        status == "running"
    )
    assert cast(dict[str, int], steps["step_counts"])["completed"] == int(
        status == "completed"
    )
