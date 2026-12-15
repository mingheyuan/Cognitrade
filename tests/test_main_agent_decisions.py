import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.core.tool_registry import CoreToolContext
from research_system.runtime.hooks import PromptFragment, StopHookOutcome
from research_system.runtime.storage.runs.run_store import RunStore
from research_system.schemas.core_runtime import (
    CoreToolResult,
    MainAgentState,
    RequestIntakeDecision,
)
from research_system.schemas.protocol import RequestEnvelope
from research_system.schemas.turn_runtime import HookConfig, HookPolicy, TurnConfig


def make_agent(root: Path) -> MainAgent:
    return MainAgent(
        settings=Mock(max_agent_tool_loop_turns=3),
        run_store=RunStore(root),
        memory_store=None,
        llm_provider=Mock(available=False),
    )


def test_route_preserves_control_and_turn_history(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    root = tmp_path / "run"
    root.mkdir()
    control = root / "execution_control.json"
    control.write_text('{"cancel_requested":true}')
    state_path = root / "main_agent_state.json"
    state_path.write_text(
        MainAgentState(
            run_id="run",
            thread_id="thread",
            request_id="req",
            status="failed",
            error="old error",
            turn_count=2,
            tool_loop_limit=7,
            transcript=[{"role": "user", "content": "history"}],
        ).model_dump_json()
    )
    request = RequestEnvelope(request_id="req", thread_id="thread", user_query="分析")
    decision = RequestIntakeDecision(
        status="accepted", request_kind="domain_task", recommended_mode="graph"
    )
    events: list[dict[str, object]] = []
    resolver = Mock(return_value=decision)
    result = agent.route(
        request=request,
        run_id="run",
        thread_id="thread",
        intake_resolver=resolver,
        runtime_context={"priority": 0},
        event_callback=events.append,
    )
    assert result == decision
    resolver.assert_called_once_with(request, runtime_context={"priority": 0})
    assert [event["event_type"] for event in events] == [
        "main_agent_started",
        "main_agent_route_started",
        "tool_call_started",
        "tool_call_completed",
        "main_agent_route_decided",
    ]
    assert events[0]["message"] == "Main Agent started evaluating the request."
    assert json.loads(control.read_text()) == {"cancel_requested": True}
    saved = MainAgentState.model_validate_json(state_path.read_text())
    assert saved.status == "running"
    assert saved.error is None
    assert (saved.turn_count, saved.tool_loop_limit) == (2, 7)
    assert saved.transcript == [{"role": "user", "content": "history"}]
    payload = json.loads((root / "agent_os_request.json").read_text())
    assert payload["request_intake"] == decision.model_dump(mode="json")
    assert payload["mode"] == "graph"


@pytest.mark.parametrize("limit", [0, 1])
def test_blocked_turn_writes_state_before_event(tmp_path: Path, limit: int) -> None:
    agent = make_agent(tmp_path)
    agent._event_turn_ids["run"] = "turn"
    hooks = Mock()
    hooks.run_stop.return_value = StopHookOutcome(
        should_block=True,
        block_reason="revise",
        continuation_fragments=[PromptFragment(text="check dates")],
    )
    follow = Mock()
    initial = MainAgentState(
        run_id="run", thread_id="thread", request_id="req", status="running"
    )
    saved: list[MainAgentState] = []

    def capture(root: Path, callback: object, name: str, **kwargs: object) -> None:
        saved.append(
            MainAgentState.model_validate_json(
                (root / "main_agent_state.json").read_text()
            )
        )

    with patch.object(agent, "_emit", side_effect=capture) as event:
        state, again = agent._apply_stop_hook_candidate(
            message="draft",
            state=initial,
            root=tmp_path,
            hook_runtime=hooks,
            turn_config=TurnConfig(
                hook_config=HookConfig(policy=HookPolicy(max_stop_continuations=limit))
            ),
            follow_up_runtime=follow,
            event_callback=None,
        )
    assert saved == [state]
    assert state.hook_iteration == 1
    assert state.stop_hook_active
    assert state.continuation == {
        "operation_id": "stop-hook:run:1",
        "source": "stop_hook",
        "hook_iteration": 1,
        "reason": "revise; check dates",
    }
    assert event.call_args.kwargs["turn_id"] == "turn"
    if limit == 0:
        assert not again
        assert state.status == "gated"
        assert state.assistant_message == "draft"
        assert event.call_args.args[2] == "stop_hook_limit_exceeded"
        assert event.call_args.kwargs["max_stop_continuations"] == 0
        follow.enqueue.assert_not_called()
    else:
        assert again
        assert state.status == "running"
        assert state.transcript == [{"role": "assistant", "content": "draft"}]
        assert state.follow_up_count == 1
        assert event.call_args.args[2] == "stop_hook_blocked"
        follow.enqueue.assert_called_once_with(
            source="hook",
            kind="hook_prompt",
            text="revise; check dates",
            operation_id="stop-hook:run:1",
        )


@pytest.mark.parametrize("prefix", ["", "run status "])
def test_empty_file_is_an_answer_even_after_failed_status(
    tmp_path: Path, prefix: str
) -> None:
    agent = make_agent(tmp_path)
    context = CoreToolContext(
        run_root=tmp_path,
        run_id="run",
        thread_id="thread",
        request_id="req",
        actor="main_agent",
    )
    results: list[CoreToolResult] = []
    replies = [
        CoreToolResult(
            tool_name="core.file.read",
            call_id="read",
            status="completed",
            output={"content": ""},
        )
    ]
    if prefix:
        replies.insert(
            0,
            CoreToolResult(
                tool_name="core.run.status",
                call_id="status",
                status="failed",
                error="missing",
            ),
        )
    with patch.object(agent.tools, "invoke", side_effect=replies) as invoke:
        message = agent._answer(
            request=RequestEnvelope(
                request_id="req", user_query=prefix + "read file data.txt"
            ),
            decision=RequestIntakeDecision(
                status="accepted", request_kind="conversation"
            ),
            context=context,
            tool_results=results,
        )
    assert message == ""
    assert results == replies
    assert [item.kwargs["tool_name"] for item in invoke.call_args_list] == [
        item.tool_name for item in replies
    ]
    assert invoke.call_args.kwargs["arguments"] == {"path": "data.txt"}
