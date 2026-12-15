"""Tool-call ordering and isolation across approvals, hooks and receipts."""

from pathlib import Path
from threading import Semaphore

import pytest

from research_system.runtime.core.tool_registry import CoreToolContext, CoreToolRegistry
from research_system.schemas.tools import ToolDefinition


class _RecordingHooks:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def run_event(
        self, event: str, payload: dict[str, object]
    ) -> tuple[bool, dict[str, object]]:
        self.events.append((event, payload))
        if event == "PreToolUse":
            return True, {"arguments": {"amount": 7}}
        return True, payload


@pytest.mark.parametrize("turn", [None, "turn-5"])
def test_approval_sees_original_arguments_and_turn_before_rewrite(
    tmp_path: Path,
    turn: str | None,
) -> None:
    hooks = _RecordingHooks()
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    registry.register(
        ToolDefinition(
            name="sample",
            description="fixture",
            requires_approval=True,
            input_schema={"type": "object", "required": ["amount"]},
        ),
        lambda arguments, _context: {"received": arguments["amount"]},
    )
    context = CoreToolContext(
        run_id="run",
        thread_id="thread",
        request_id="request",
        turn_id=turn,
        run_root=tmp_path,
        actor="main_agent",
        approval_id="approved",
        authorize_approval=lambda value: value == "approved",
        hook_runtime=hooks,
    )
    arguments: dict[str, object] = {"original": True}
    result = registry.invoke(
        tool_name="sample",
        arguments=arguments,
        context=context,
        node_id="node",
    )
    assert arguments == {"original": True}
    assert result.output == {"received": 7}
    assert [name for name, _ in hooks.events] == [
        "PermissionRequest",
        "PreToolUse",
        "PostToolUse",
    ]
    assert hooks.events[0][1] == {
        "run_id": "run",
        "thread_id": "thread",
        "request_id": "request",
        "turn_id": turn,
        "tool_name": "sample",
        "arguments": arguments,
        "approval_id": "approved",
    }
    assert hooks.events[1][1]["arguments"] == arguments
    assert hooks.events[1][1]["node_id"] == "node"
    assert hooks.events[2][1]["call_id"] == result.call_id
    assert hooks.events[2][1]["output"] == result.output


@pytest.mark.parametrize("limited", [False, True])
def test_rate_limit_precedes_receipt_and_receipt_skips_the_handler(
    tmp_path: Path, limited: bool
) -> None:
    events: list[str] = []
    calls: list[dict[str, object]] = []

    def record(
        arguments: dict[str, object], _context: CoreToolContext
    ) -> dict[str, object]:
        calls.append(arguments)
        return {"saved": 1}

    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    registry.register(
        ToolDefinition(
            name="store",
            description="fixture",
            rate_limit_per_minute=1 if limited else None,
            idempotency_required=True,
        ),
        record,
    )
    context = CoreToolContext(
        run_id="run",
        thread_id="thread",
        request_id="request",
        run_root=tmp_path,
        actor="main_agent",
        idempotency_key="one",
        event_callback=lambda event: events.append(event["event_type"]),
    )
    first = registry.invoke(tool_name="store", arguments=None, context=context)
    second = registry.invoke(tool_name="store", arguments={}, context=context)
    assert first.status == "completed"
    assert calls == [{}]
    assert events[:2] == ["tool_call_started", "tool_call_completed"]
    if limited:
        assert second.status == "rejected"
        assert second.error == "Tool 调用频率已超过限制"
        assert events[2:] == ["tool_call_rejected"]
    else:
        assert second.status == "completed"
        assert second.metadata == {"idempotency_hit": True}
        assert second.output == first.output
        assert events[2:] == ["tool_call_idempotency_hit"]


def test_missing_resource_key_releases_both_slots_before_rejection(
    tmp_path: Path,
) -> None:
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    registry.register(
        ToolDefinition(
            name="slot",
            description="fixture",
            resource_key_fields=["asset"],
            max_concurrency=1,
        ),
        lambda arguments, _context: arguments,
    )
    global_slot = Semaphore(1)
    events: list[str] = []
    context = CoreToolContext(
        run_id="run",
        thread_id="thread",
        request_id="request",
        run_root=tmp_path,
        actor="main_agent",
        tool_semaphore=global_slot,
        event_callback=lambda event: events.append(event["event_type"]),
    )
    early = registry.invoke(tool_name="slot", arguments={}, context=context)
    assert early.status == "rejected"
    assert global_slot.acquire(blocking=False)
    global_slot.release()
    later = registry.invoke(tool_name="slot", arguments={"asset": "a"}, context=context)
    assert later.status == "completed"
    assert events == [
        "tool_call_rejected",
        "tool_resource_lease_acquired",
        "tool_call_started",
        "tool_call_completed",
        "tool_resource_lease_released",
    ]


def test_failed_result_hook_error_propagates_and_releases_slot(tmp_path: Path) -> None:
    class FaultyHook:
        def run_event(
            self, event: str, payload: dict[str, object]
        ) -> tuple[bool, dict[str, object]]:
            if event == "PostToolUse":
                assert payload["status"] == "failed"
                raise ValueError("post failure")
            return True, payload

    global_slot = Semaphore(1)
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    registry.register(
        ToolDefinition(name="sample", description="fixture", source_refs_required=True),
        lambda _arguments, _context: {},
    )
    context = CoreToolContext(
        run_id="run",
        thread_id="thread",
        request_id="request",
        run_root=tmp_path,
        actor="main_agent",
        tool_semaphore=global_slot,
        hook_runtime=FaultyHook(),
    )
    with pytest.raises(ValueError, match="post failure"):
        registry.invoke(tool_name="sample", arguments={}, context=context)
    assert global_slot.acquire(blocking=False)
    global_slot.release()
