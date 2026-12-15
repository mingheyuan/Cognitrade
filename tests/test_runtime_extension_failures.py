"""Offline boundaries for hooks, leases, SDK teardown and background activity."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock, patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from research_system.adapters.storage.resource_lease import (
    RedisResourceLeaseStore,
    ResourceLeaseStoreError,
)
from research_system.runtime.core.tool_registry import CoreToolContext, CoreToolRegistry
from research_system.runtime.follow_up import mailbox_lease
from research_system.runtime.hooks import HookRuntime
from research_system.runtime.providers.codex_transport import close_owned_runtime
from research_system.runtime.providers.errors import CodexTurnError
from research_system.schemas.tools import ToolDefinition
from research_system.services.memory.maintenance import MemoryExpirationScheduler


def test_mailbox_write_failure_does_not_leave_an_unreadable_lease(tmp_path: Path) -> None:
    with (
        patch("research_system.runtime.follow_up.json.dump", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
        mailbox_lease(tmp_path, "run-1"),
    ):
        pytest.fail("failed lease must not be granted")
    with mailbox_lease(tmp_path, "run-1"):
        assert (tmp_path / "turn_mailbox_lease.json").is_file()
    assert not (tmp_path / "turn_mailbox_lease.json").exists()


def test_redis_outage_retains_operation_and_source() -> None:
    client = Mock()
    store = RedisResourceLeaseStore("redis://unused", client=client)
    error = RedisConnectionError("disconnected")
    client.set.side_effect = error
    with pytest.raises(ResourceLeaseStoreError, match="acquire") as caught:
        store.acquire(resource_key="test", metadata={}, lease_seconds=3)
    assert caught.value.__cause__ is error
    client.set.side_effect = None
    client.set.return_value = True
    lease = store.acquire(resource_key="test", metadata={}, lease_seconds=3)
    assert lease is not None
    client.eval.side_effect = error
    with pytest.raises(ResourceLeaseStoreError, match="renew") as caught:
        store.renew(lease, lease_seconds=3)
    assert caught.value.__cause__ is error
    with pytest.raises(ResourceLeaseStoreError, match="release") as caught:
        store.release(lease)
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(("policy", "allowed"), [("fail_open", True), ("fail_closed", False)])
def test_hook_failure_keeps_decision_policy(
    caplog: pytest.LogCaptureFixture, policy: Literal["fail_open", "fail_closed"], allowed: bool,
) -> None:
    hooks = HookRuntime()
    hooks.register("PreToolUse", Mock(side_effect=RuntimeError("private input")),
                   name="offline", failure_mode=policy)
    outcome, _ = hooks.run_event("PreToolUse", {"arguments": {}})
    assert outcome is allowed
    assert "hooks.event failed type=RuntimeError count=" in caplog.text
    assert "private input" not in caplog.text


@pytest.mark.parametrize(("recover", "expected"), [(True, "completed"), (False, "failed")])
def test_tool_uses_only_its_declared_retry(
    tmp_path: Path, recover: bool, expected: str, caplog: pytest.LogCaptureFixture,
) -> None:
    registry = CoreToolRegistry()
    handler = Mock(side_effect=[TimeoutError("private query"), {"ok": True} if recover else OSError()])
    registry.register(ToolDefinition(name="market.lookup", description="Offline", max_retries=1), handler)
    result = registry.invoke(
        tool_name="market.lookup", arguments={},
        context=CoreToolContext(run_id="r", thread_id="t", request_id="q", run_root=tmp_path,
                                actor="main_agent"),
    )
    assert result.status == expected
    assert handler.call_count == 2
    assert "tools.attempt failed type=TimeoutError count=" in caplog.text
    assert "private query" not in caplog.text


def test_sdk_child_exit_timeout_cannot_report_success() -> None:
    process = Mock()
    process.wait.side_effect = subprocess.TimeoutExpired("offline", timeout=2)
    client = SimpleNamespace(close=AsyncMock(), _client=SimpleNamespace(_sync=SimpleNamespace(_proc=process)))
    with pytest.raises(CodexTurnError, match="codex_runtime_exit_unconfirmed"):
        asyncio.run(close_owned_runtime(client))
    client.close.assert_awaited_once()
    process.wait.assert_called_once_with(timeout=2)


def test_expiration_recovers_on_next_tick(caplog: pytest.LogCaptureFixture) -> None:
    completed = Event()
    store = Mock()

    def expire() -> list[str]:
        if store.expire_records.call_count == 1:
            raise OSError("private metadata")
        completed.set()
        return ["first"]

    store.expire_records.side_effect = expire
    scheduler = MemoryExpirationScheduler(store, interval_seconds=0.01)
    scheduler.start()
    try:
        assert completed.wait(2)
    finally:
        scheduler.stop()
    assert "memory.expire failed type=OSError count=" in caplog.text
    assert "private metadata" not in caplog.text
