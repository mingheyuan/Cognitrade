"""Exercise turn ownership and event ordering with local checkpoints only."""

from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest

from research_system.runtime.storage.jsonl import read_json, read_jsonl, write_json
from research_system.runtime.storage.runs.run_store import RunPaths, RunStore
from research_system.runtime.turn_runner import (
    CoreLoopExecutor,
    TurnContext,
    TurnRunner,
)
from research_system.schemas.core_runtime import RequestIntakeDecision
from research_system.schemas.execution_runtime import ExecutionRunResult
from research_system.schemas.protocol import (
    ProgressState,
    RequestEnvelope,
    ResponseEnvelope,
)
from research_system.schemas.subagents import RoleContract
from research_system.schemas.turn_runtime import (
    ChildTurnSnapshot,
    FollowUpConfig,
    FollowupTaskRequest,
    TaskOutcome,
    TurnConfig,
    TurnSnapshot,
)


class LocalSteps:
    def step(self, context: TurnContext) -> ExecutionRunResult:
        raise AssertionError("Unexpected graph execution")

    def execute(self, context: TurnContext) -> TaskOutcome:
        return TaskOutcome(execution_mode="core", status="completed", result="ok")


class Scenario(NamedTuple):
    runner: TurnRunner
    request: RequestEnvelope
    run_id: str
    paths: RunPaths
    decision: RequestIntakeDecision


@pytest.fixture
def scenario(tmp_path: Path) -> Scenario:
    request = RequestEnvelope(user_id="u", tenant_id="tenant", user_query="verify")
    store = RunStore(tmp_path)
    run_id, paths, _ = store.create_run(request, "core.conversation.answer")
    executor = LocalSteps()
    agent = SimpleNamespace(
        tools=None,
        _event_turn_ids={run_id: "original"},
        _provider_tool_turn=executor.execute,
        _trim_transcript=executor.execute,
        _assistant_artifact=executor.execute,
    )
    runner = TurnRunner(
        run_store=store,
        main_agent=agent,
        graph_adapter=executor,
        core_executor=executor,
    )
    decision = RequestIntakeDecision(
        status="accepted", request_kind="conversation", recommended_mode="core"
    )
    return Scenario(runner, request, run_id, paths, decision)


def test_lost_callback_cannot_erase_committed_events(scenario: Scenario) -> None:
    runner, request, run_id, paths, decision = scenario
    seen = []

    def lose_event(event: dict[str, object]) -> None:
        seen.append(event["event_id"])
        raise OSError("disconnected")

    result = runner.execute_task(
        request=request,
        run_id=run_id,
        thread_id="t",
        decision=decision,
        execution_mode="core",
        event_callback=lose_event,
    )
    assert result.status == "completed"
    turn = TurnSnapshot.model_validate(read_json(paths.turn_state))
    events = read_jsonl(paths.root / "execution_events.jsonl")
    assert seen == [e["event_id"] for e in events]
    assert events[-1]["event_type"] == "turn_completed"
    assert turn.last_event_id == seen[-1]
    assert turn.sequence == events[-1]["sequence"] == len(events)


def test_replacement_lease_survives_previous_execution(scenario: Scenario) -> None:
    runner, request, run_id, paths, decision = scenario
    lease = paths.root / "turn_worker_lease.json"
    claim = {"owner": "new-worker", "expires_at": "2099-01-01T00:00:00Z"}

    def transfer(event: dict[str, object]) -> None:
        if event["event_type"] == "turn_started":
            write_json(lease, claim)

    runner.execute_task(
        request=request,
        run_id=run_id,
        thread_id="t",
        decision=decision,
        execution_mode="core",
        event_callback=transfer,
    )
    assert read_json(lease) == claim
    with pytest.raises(ValueError, match="another worker"):
        runner.resume(run_id)


def test_wrong_tenant_cannot_start_terminal_recovery(scenario: Scenario) -> None:
    runner, request, run_id, paths, decision = scenario
    initial = TurnSnapshot(
        run_id=run_id,
        thread_id="t",
        request_id=request.request_id,
        status="failed",
        tenant_id=request.tenant_id,
    )
    write_json(paths.turn_state, initial.model_dump(mode="json"))
    with pytest.raises(PermissionError, match="tenant_id"):
        runner.resume(
            run_id,
            request=request.model_copy(update={"tenant_id": "different"}),
            decision=decision,
        )
    assert read_json(paths.turn_state) == initial.model_dump(mode="json")
    assert not (paths.root / "turn_history.jsonl").exists()


def test_delivery_verifies_nested_artifact_ids(scenario: Scenario) -> None:
    runner, request, run_id, paths, decision = scenario
    outcome = runner.execute_task(
        request=request,
        run_id=run_id,
        thread_id="t",
        decision=decision,
        execution_mode="core",
    )
    response = ResponseEnvelope(
        request_id=request.request_id,
        run_id=run_id,
        status="completed",
        message="ok",
        progress=ProgressState(status_message="done", percent=100),
        result={"source_artifact_ids": ["cross-run"]},
    )
    with pytest.raises(ValueError, match="outside the current Run: cross-run"):
        runner.finalize(outcome=outcome, response_factory=lambda result: response)
    assert not (paths.root / "response.json").exists()


def test_child_failure_updates_parent_once_and_restores_event_scope(
    scenario: Scenario,
) -> None:
    runner, request, run_id, paths, _ = scenario
    role = RoleContract(
        role_id="analyst", display_name="Analyst", role_version="1", objective="Verify"
    )
    child = ChildTurnSnapshot(
        child_turn_id="child",
        parent_turn_id="root",
        parent_run_id=run_id,
        role_id=role.role_id,
        role_contract=role.model_dump(mode="json"),
        status="completed",
    )
    turn = TurnSnapshot(
        turn_id="root",
        run_id=run_id,
        thread_id="t",
        request_id=request.request_id,
        status="running",
        child_turns=[child],
        config=TurnConfig(follow_up_config=FollowUpConfig()),
    )
    write_json(paths.turn_state, turn.model_dump(mode="json"))
    follow = FollowupTaskRequest(
        parent_turn_id="root",
        target_child_turn_id="child",
        target_agent_id=role.role_id,
        message="Review",
        operation_id="once",
    )
    with patch.object(
        CoreLoopExecutor, "execute", side_effect=RuntimeError("worker failed")
    ) as execute:
        first = runner.followup_task(run_id, follow)
        again = runner.followup_task(run_id, follow)
    execute.assert_called_once()
    assert first.accepted and again.duplicate
    parent = TurnSnapshot.model_validate(read_json(paths.turn_state))
    assert parent.status == "running"
    assert len(parent.child_turns) == 2
    assert parent.child_turns[-1].status == "failed"
    assert parent.child_turns[-1].child_turn_id == first.target_turn_id
    assert runner.main_agent._event_turn_ids == {run_id: "original"}
    events = read_jsonl(paths.root / "execution_events.jsonl")
    assert sum(e["event_type"] == "child_turn_failed" for e in events) == 1
