"""Run continuation and the narrower response status contract."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.schemas import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    RequestEnvelope,
)


@pytest.mark.parametrize(
    ("status", "turn", "resumed"),
    [
        ("paused", "completed", True),
        ("running", "failed", True),
        ("completed", "completed", False),
    ],
)
def test_core_continuation_uses_the_current_turn(
    status: str, turn: str, resumed: bool
) -> None:
    agent = Mock()
    runs = object.__new__(AgentOSRunService)
    runs.agent_os = agent
    runs._fund_holding_reports = None
    agent.inspect_run.return_value = {
        "mode": "core",
        "snapshot": {
            "status": status,
            "run_id": "r",
            "thread_id": "t",
            "request_id": "q",
        },
        "turn": {"status": turn},
    }
    agent.resume.return_value = Mock(
        status="completed", message="done", artifact_ids=["final"]
    )
    result = runs.resume("r")
    if resumed:
        agent.resume.assert_called_once_with("r")
        assert result["artifact_ids"] == ["final"]
        assert result["message"] == "done"
    else:
        agent.resume.assert_not_called()
        assert result["status"] == status
    assert result["resumable"] is False


@pytest.mark.parametrize("status", ["received", "ready"])
def test_graph_initial_state_is_not_a_response(status: str) -> None:
    agent = Mock()
    runs = object.__new__(AgentOSRunService)
    runs.agent_os = agent
    runs._fund_holding_reports = None
    agent.inspect_run.return_value = {"artifacts": []}
    snapshot = ExecutionRunSnapshot.model_validate(
        {
            "run_id": "r",
            "thread_id": "t",
            "request_id": "q",
            "status": status,
            "graph": {"graph_id": "g", "objective": "test", "domain_id": "offline"},
        }
    )
    with pytest.raises(ValidationError) as error:
        runs._response(
            RequestEnvelope(user_query="test"), ExecutionRunResult(snapshot=snapshot)
        )
    (failure,) = error.value.errors()
    assert failure["loc"] == ("status",)
    assert failure["type"] == "literal_error"
    assert failure["input"] == status
