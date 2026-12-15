import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.storage.jsonl import write_json
from research_system.schemas.core_runtime import CoreToolResult, MainAgentState
from research_system.schemas.turn_runtime import PendingInputItem
from tests.test_core_session_start import make_context


def model_provider() -> Mock:
    provider = Mock(available=True, deterministic_core_routing=False)
    provider.complete_with_tools.return_value = {"kind": "message", "message": "new"}
    return provider


@pytest.mark.parametrize(
    ("status", "calls", "message"),
    [("running", 1, "new"), ("response_ready", 0, "saved")],
)
def test_resume_uses_same_turn_at_limit(
    tmp_path: Path, status: str, calls: int, message: str
) -> None:
    context = make_context(tmp_path)
    context.resume = True
    provider = model_provider()
    context.main_agent.llm_provider = provider
    state = MainAgentState(
        run_id="run",
        thread_id="thread",
        request_id="req",
        turn_count=2,
        tool_loop_limit=2,
    )
    write_json(tmp_path / "main_agent_state.json", state.model_dump(mode="json"))
    path = tmp_path / "provider_checkpoint.json"
    checkpoint: dict[str, object] = {"status": status, "turn_index": 2}
    if status == "response_ready":
        checkpoint["response"] = {"kind": "message", "message": "saved"}
    write_json(path, checkpoint)
    result = CoreLoopExecutor(context.main_agent).execute(context)
    assert result.status == "completed"
    assert result.result.message == message
    assert result.usage["model_turns"] == 2
    assert provider.complete_with_tools.call_count == calls
    saved = json.loads(path.read_text())
    assert saved["status"] == "handled"
    assert saved["operation_id"] == "model:run:2"


def test_tool_approval_preserves_ready_response_and_stops_batch(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    provider = model_provider()
    context.main_agent.llm_provider = provider
    provider.complete_with_tools.return_value = {
        "kind": "tool_calls",
        "tool_calls": [
            {
                "tool_name": "core.file.read",
                "arguments": {"path": "a"},
                "call_id": "read",
            },
            {
                "tool_name": "core.file.read",
                "arguments": {"path": "b"},
                "call_id": "later",
            },
        ],
    }
    tool = Mock(
        return_value=CoreToolResult(
            tool_name="core.file.read",
            call_id="tool",
            status="waiting_approval",
            metadata={"approval_id": "approval"},
        )
    )
    context.main_agent.tools.invoke = tool
    outcome = CoreLoopExecutor(context.main_agent).execute(context)
    assert outcome.status == "waiting_approval"
    assert outcome.pending_approval_ids == ["approval"]
    assert outcome.continuation == {
        "source": "tool_approval",
        "approval_id": "approval",
        "operation_id": "read",
        "tool_name": "core.file.read",
    }
    tool.assert_called_once()
    assert tool.call_args.kwargs["arguments"] == {"path": "a"}
    assert tool.call_args.kwargs["context"].idempotency_key == "run:read:core.file.read"
    checkpoint = json.loads((tmp_path / "provider_checkpoint.json").read_text())
    assert checkpoint["status"] == "response_ready"
    assert [call["call_id"] for call in checkpoint["response"]["tool_calls"]] == [
        "read",
        "later",
    ]


def test_rejected_pending_input_precedes_pause_and_model(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    provider = model_provider()
    context.main_agent.llm_provider = provider
    follow = Mock()
    item = PendingInputItem(
        source="user", kind="user_input", text="补充", operation_id="user2"
    )
    follow.deliver_current.return_value = [item]
    context.follow_up_runtime = follow
    hooks = Mock()
    hooks.run_event.return_value = (False, {"_hook_block_reason": "blocked"})
    context.hook_runtime = hooks
    write_json(tmp_path / "execution_control.json", {"pause_requested": True})
    outcome = CoreLoopExecutor(context.main_agent).execute(context)
    assert outcome.status == "gated"
    assert outcome.result.message == "blocked"
    assert outcome.continuation == {
        "input_id": item.input_id,
        "operation_id": "user-prompt-submit:user2",
        "reason": "blocked",
        "source": "user_prompt_submit_hook",
    }
    provider.complete_with_tools.assert_not_called()
    assert not (tmp_path / "provider_checkpoint.json").exists()


@pytest.mark.parametrize("flag", ["needs_follow_up", "model_needs_follow_up"])
def test_intermediate_message_has_a_completed_checkpoint(
    tmp_path: Path, flag: str
) -> None:
    context = make_context(tmp_path)
    provider = model_provider()
    context.main_agent.llm_provider = provider
    provider.complete_with_tools.return_value = {
        "kind": "message",
        "message": "partial",
        flag: True,
    }
    follow = Mock(follow_up_count=2)
    follow.deliver_current.return_value = []
    follow.current_inputs.return_value = []
    context.follow_up_runtime = follow
    outcome = CoreLoopExecutor(context.main_agent).execute(context)
    assert outcome.status == "running"
    assert outcome.continuation == {
        "source": "model_follow_up",
        "operation_id": "model-follow-up:run:1",
    }
    follow.record_model_follow_up.assert_called_once_with()
    saved = json.loads((tmp_path / "provider_checkpoint.json").read_text())
    assert saved["status"] == "handled"
    assert saved["transcript"][-1] == {"role": "assistant", "content": "partial"}
