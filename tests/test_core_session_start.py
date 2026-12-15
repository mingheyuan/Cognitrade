import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.storage.runs.run_store import RunStore
from research_system.runtime.turn_context import TurnContext
from research_system.schemas.core_runtime import MainAgentState, RequestIntakeDecision
from research_system.schemas.protocol import RequestEnvelope
from research_system.schemas.subagents import RoleContract
from research_system.schemas.turn_runtime import TurnConfig, TurnSnapshot


def make_context(root: Path) -> TurnContext:
    store = RunStore(root)
    agent = MainAgent(
        settings=Mock(max_agent_tool_loop_turns=3), run_store=store, memory_store=None
    )
    cfg = TurnConfig()
    return TurnContext(
        request=RequestEnvelope(
            user_query="检查历史",
            request_id="req",
            thread_id="thread",
            user_id="user",
            tenant_id="tenant",
        ),
        decision=RequestIntakeDecision(
            status="accepted", request_kind="conversation", intent="core.answer"
        ),
        run_id="run",
        thread_id="thread",
        turn=TurnSnapshot(
            turn_id="turn",
            run_id="run",
            thread_id="thread",
            request_id="req",
            config=cfg,
        ),
        config=cfg,
        run_store=store,
        main_agent=agent,
        storage_root=root,
    )


@pytest.mark.parametrize(
    ("resume", "recover", "error", "expected"),
    [
        (True, False, "interrupted", "failed"),
        (True, False, None, "running"),
        (True, True, "interrupted", "running"),
        (False, True, "interrupted", "running"),
        (False, False, "interrupted", "running"),
    ],
)
def test_turn_start_separates_recovery_from_resume(
    tmp_path: Path, resume: bool, recover: bool, error: str | None, expected: str
) -> None:
    context = make_context(tmp_path)
    context.resume = resume
    context.recovery_continuation = recover
    control = tmp_path / "execution_control.json"
    control.write_text('{"pause_requested":true}')
    path = tmp_path / "main_agent_state.json"
    initial = MainAgentState(
        run_id="run",
        thread_id="thread",
        request_id="req",
        status="failed",
        mode="graph",
        error=error,
        tool_loop_limit=8,
        turn_count=3,
        missing_fields=["ticker"],
        clarification_question="ticker?",
        transcript=[{"role": "user", "content": "old"}],
    )
    path.write_text(initial.model_dump_json())
    session = CoreLoopExecutor(context.main_agent)._prepare(context)
    saved = MainAgentState.model_validate_json(path.read_text())
    assert saved == session.state
    assert saved.status == expected
    assert (saved.turn_count, saved.tool_loop_limit) == (3, 8)
    assert saved.transcript == session.transcript == initial.transcript
    assert json.loads(control.read_text()) == {"pause_requested": True}
    if expected == "failed":
        assert saved == initial
    else:
        assert saved.error is None
        assert saved.mode == ("graph" if resume or recover else "core")
        assert saved.missing_fields == ([] if resume or recover else ["ticker"])


def test_child_role_reuses_bound_approval_and_restricts_tools(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    context.child_role_id = "audit"
    context.parent_turn_id = "parent"
    context.role_contract = RoleContract(
        role_id="review",
        role_version="1",
        display_name="Review",
        objective="check",
        requires_approval=True,
        allowed_tools=["core.file.read"],
        denied_tools=["core.file.search"],
        allowed_permissions=["read"],
    )
    executor = CoreLoopExecutor(context.main_agent)
    first = executor._prepare(context)
    assert first.state.status == "waiting_approval"
    assert first.state.pending_approval_ids == [context.role_approval_id]
    assert first.context.actor == "subagent:audit"
    assert first.context.allowed_tools == frozenset({"core.file.read"})
    assert first.context.allowed_permissions == frozenset({"read"})
    assert first.transcript == [{"role": "user", "content": "检查历史"}]
    context.resume = True
    again = executor._prepare(context)
    assert again.state.pending_approval_ids == first.state.pending_approval_ids
    rows = (tmp_path / "approvals.jsonl").read_text().splitlines()
    assert len(rows) == 1
    approval = json.loads(rows[0])
    assert (approval["user_id"], approval["tenant_id"]) == ("user", "tenant")
    assert approval["approval_id"] == context.role_approval_id
    assert approval["capability"] == "review"
    assert approval["node_id"] == "child_role:audit"
