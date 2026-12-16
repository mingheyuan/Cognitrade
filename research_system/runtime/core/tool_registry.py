from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, RLock, Semaphore, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict, cast

import jsonschema

from research_system.adapters.storage.resource_lease import (
    FileResourceLeaseStore,
    ResourceLease,
    ResourceLeaseStore,
    ResourceLeaseStoreError,
    build_resource_lease_store,
)
from research_system.common.records import parse_required_record
from research_system.runtime.core.approvals import HumanApprovalStore
from research_system.runtime.event_store import (
    append_canonical_event,
    record_runtime_failure,
)
from research_system.runtime.presentation.display import localize_runtime_error
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.schemas.core_runtime import (
    CoreToolCall,
    CoreToolResult,
    RequestIntakeDecision,
)
from research_system.schemas.events import EventEnvelope
from research_system.schemas.memory import MemoryLayer
from research_system.schemas.state_machine import ToolCallStatus
from research_system.schemas.tools import ToolDefinition
from research_system.schemas.turn_runtime import FollowupTaskRequest, FollowupTaskResult

if TYPE_CHECKING:
    from research_system.adapters.vendors.mcp_source_registry import (
        McpServerSource,
        McpSourceRegistry,
    )
    from research_system.configuration import Settings
    from research_system.runtime.core.artifact_board import ArtifactBoard
    from research_system.schemas.domain_pack import DomainPackManifest
    from research_system.services.memory.layers import LayeredMemoryStore


class _PackTools(Protocol):
    def list(self) -> Sequence[DomainPackManifest]: ...

    def tool_definitions(self, *, domain_id: str) -> Sequence[ToolDefinition]: ...

    def resolve_callable(self, *, domain_id: str, implementation: str) -> _ToolHandler: ...


class _ToolHooks(Protocol):
    def run_event(self, event: str, payload: dict[str, object]) -> tuple[bool, dict[str, object]]: ...


class _SkillRunner(Protocol):
    def run(self, skill_name: str, **kwargs: object) -> dict[str, object]: ...


class _FileMatch(TypedDict):
    path: str
    line: int
    text: str


def utc_now() -> datetime:
    return datetime.now(UTC)


class CoreToolError(RuntimeError):
    pass


@dataclass(frozen=True)
class CoreToolContext:
    run_id: str
    thread_id: str
    request_id: str
    run_root: Path
    actor: str
    turn_id: str | None = None
    cache_root: Path | None = None
    worker_id: str | None = None
    user_id: str | None = None
    tenant_id: str | None = None
    artifact_board: ArtifactBoard | None = None
    memory_store: LayeredMemoryStore | None = None
    skill_runtime: _SkillRunner | None = None
    settings: Settings | None = None
    graph_supplier: Callable[[], dict[str, object] | None] | None = None
    request_intake_supplier: Callable[..., RequestIntakeDecision] | None = None
    cancellation: Event | None = None
    event_callback: Callable[[dict[str, Any]], None] | None = None
    progress_emitter: Callable[[dict[str, Any]], None] | None = None
    allowed_tools: frozenset[str] | None = None
    allowed_permissions: frozenset[str] | None = None
    authorize_call: Callable[[], bool] | None = None
    authorize_approval: Callable[[str], bool] | None = None
    approval_id: str | None = None
    idempotency_key: str | None = None
    rate_limit_key: str | None = None
    tool_semaphore: Semaphore | None = None
    hook_runtime: _ToolHooks | None = None
    followup_task_handler: Callable[[FollowupTaskRequest], FollowupTaskResult] | None = None
    approval_store: HumanApprovalStore | None = None


# Each handler's argument types come from its own JSON Schema.
_ToolHandler = Callable[[dict[str, Any], CoreToolContext], dict[str, object]]


@dataclass(frozen=True)
class _RegisteredTool:
    definition: ToolDefinition
    handler: _ToolHandler


@dataclass
class _ResourceLease:
    store: ResourceLeaseStore
    record: ResourceLease

    @property
    def lease_id(self) -> str:
        return self.record.lease_id

    @property
    def resource_key(self) -> str:
        return self.record.resource_key

    @property
    def expires_at(self) -> str:
        return self.record.expires_at


class _ResourceLeaseHeartbeat:
    def __init__(
        self,
        *,
        lease: _ResourceLease,
        lease_seconds: float,
        context: CoreToolContext,
        registry: CoreToolRegistry,
        call: CoreToolCall,
        definition: ToolDefinition,
    ) -> None:
        self.lease = lease
        self.lease_seconds = lease_seconds
        self.context = context
        self.registry = registry
        self.call = call
        self.definition = definition
        self.stop_event = Event()
        self.lost_event = Event()
        self.thread: Thread | None = None

    def start(self) -> None:
        self.thread = Thread(target=self._run, name="agent-os-tool-lease-heartbeat", daemon=True)
        self.thread.start()

    def stop(self) -> bool:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=max(1.0, self.lease_seconds))
        return self.lost_event.is_set()

    def _run(self) -> None:
        interval = max(0.05, min(5.0, self.lease_seconds / 3.0))
        while not self.stop_event.wait(interval):
            try:
                renewed = self.lease.store.renew(
                    self.lease.record,
                    lease_seconds=self.lease_seconds,
                )
            except ResourceLeaseStoreError as exc:
                self._lost(f"resource lease renewal failed: {exc}")
                return
            if renewed is None:
                self._lost("resource lease is no longer owned by this Tool call")
                return
            self.lease.record = renewed
            self.registry._emit(
                self.context,
                "tool_resource_lease_renewed",
                call=self.call,
                definition=self.definition,
                extra={
                    "resource_key": self.lease.resource_key,
                    "lease_id": self.lease.lease_id,
                    "lease_expires_at": self.lease.expires_at,
                },
            )

    def _lost(self, reason: str) -> None:
        self.lost_event.set()
        if self.context.cancellation is not None:
            self.context.cancellation.set()
        self.registry._emit(
            self.context,
            "tool_resource_lease_lost",
            call=self.call,
            definition=self.definition,
            extra={
                "resource_key": self.lease.resource_key,
                "lease_id": self.lease.lease_id,
                "reason": reason,
            },
        )


@dataclass
class _ToolInvocation:
    registry: CoreToolRegistry
    context: CoreToolContext
    tool_name: str
    arguments: dict[str, object]
    graph_revision: int | None
    node_id: str | None

    def dispatch(self) -> CoreToolResult:
        try:
            definition = self.registry.definition(self.tool_name)
        except CoreToolError as exc:
            return self._rejected(str(exc))
        denied = self._check_caller(definition)
        if denied is not None:
            return denied
        if definition.requires_approval:
            approval = self._check_approval()
            if approval is not None:
                return approval
        if definition.idempotency_required and not self.context.idempotency_key:
            return self._rejected("Tool 调用需要 idempotency_key")
        if self.context.cancellation is not None and self.context.cancellation.is_set():
            return self._rejected("Tool 调用已在执行前取消", status="cancelled")
        invalid = self._parse_arguments(definition)
        if invalid is not None:
            return invalid
        if not self.registry._acquire_rate_slot(self.tool_name, definition, self.context):
            return self._rejected("Tool 调用频率已超过限制")
        receipt = self.registry._load_idempotency_receipt(self.context, self.tool_name)
        if receipt is not None:
            return self._parse_receipt(definition, receipt)
        return self._reserve_execution(definition)

    def _call(self) -> CoreToolCall:
        return CoreToolCall(
            tool_name=self.tool_name,
            arguments=self.arguments,
            actor=self.context.actor,
            run_id=self.context.run_id,
            thread_id=self.context.thread_id,
            request_id=self.context.request_id,
            graph_revision=self.graph_revision,
            node_id=self.node_id,
            idempotency_key=self.context.idempotency_key,
        )

    def _rejected(
        self,
        error: str,
        *,
        status: ToolCallStatus = "rejected",
        retryable: bool = False,
        metadata: dict[str, object] | None = None,
    ) -> CoreToolResult:
        call = self._call()
        result = CoreToolResult(
            call_id=call.call_id,
            tool_name=self.tool_name,
            status=status,
            error=localize_runtime_error(error, fallback="Tool 调用被拒绝。"),
            retryable=retryable,
            metadata=metadata if metadata is not None else {},
        )
        self.registry._emit(self.context, "tool_call_rejected", call=call, result=result)
        return result

    def _check_caller(self, definition: ToolDefinition) -> CoreToolResult | None:
        context = self.context
        if context.allowed_tools is not None and self.tool_name not in context.allowed_tools:
            return self._rejected("Tool 不在当前调用方策略允许范围内")
        caller = "subagent" if context.actor.startswith("subagent:") else context.actor
        if caller not in definition.allowed_callers:
            return self._rejected(f"Tool 不适用于当前调用方类型：{caller}")
        if context.allowed_permissions is not None and not set(definition.permissions).issubset(
            context.allowed_permissions
        ):
            return self._rejected("Tool 权限超出当前调用方策略范围")
        if context.authorize_call is not None and not context.authorize_call():
            return self._rejected("当前运行的 Tool 调用预算已耗尽")
        return None

    def _check_approval(self) -> CoreToolResult | None:
        context = self.context
        if context.hook_runtime is not None:
            allowed, _ = context.hook_runtime.run_event(
                "PermissionRequest",
                {
                    "run_id": context.run_id,
                    "thread_id": context.thread_id,
                    "request_id": context.request_id,
                    "turn_id": context.turn_id,
                    "tool_name": self.tool_name,
                    "arguments": dict(self.arguments),
                    "approval_id": context.approval_id,
                },
            )
            if not allowed:
                return self._rejected("PermissionRequest hook 已阻止 Tool 调用")
        if not context.approval_id:
            if context.approval_store is None:
                return self._rejected("Tool 执行前需要人工审批")
            approval_id = self.registry._request_tool_approval(
                context=context,
                tool_name=self.tool_name,
                arguments=self.arguments,
                graph_revision=self.graph_revision,
                node_id=self.node_id,
            )
            return self.registry._approval_required(
                context=context,
                tool_name=self.tool_name,
                arguments=self.arguments,
                graph_revision=self.graph_revision,
                node_id=self.node_id,
                approval_id=approval_id,
            )
        if context.authorize_approval is None:
            return self._rejected("未配置 Tool 审批授权器")
        if not context.authorize_approval(context.approval_id):
            return self._rejected("Tool 审批无效或已被撤销")
        return None

    def _parse_arguments(self, definition: ToolDefinition) -> CoreToolResult | None:
        context = self.context
        if context.hook_runtime is not None:
            allowed, rewritten = context.hook_runtime.run_event(
                "PreToolUse",
                {
                    "run_id": context.run_id,
                    "thread_id": context.thread_id,
                    "request_id": context.request_id,
                    "tool_name": self.tool_name,
                    "arguments": dict(self.arguments),
                    "node_id": self.node_id,
                },
            )
            if not allowed:
                return self._rejected("PreToolUse hook 已阻止 Tool 调用")
            override = rewritten.get("arguments")
            if isinstance(override, dict):
                self.arguments = override
        # Handlers may mutate their input. Keep a shallow copy after the hook has selected it.
        self.arguments = dict(self.arguments)
        try:
            jsonschema.validate(instance=self.arguments, schema=definition.input_schema or {"type": "object"})
        except jsonschema.ValidationError:
            return self._rejected("Tool 输入 schema 校验失败，请检查参数格式。")
        return None

    def _parse_receipt(self, definition: ToolDefinition, receipt: Mapping[str, object]) -> CoreToolResult:
        call = self._call()
        result = CoreToolResult(
            call_id=call.call_id,
            tool_name=self.tool_name,
            status="completed",
            output=dict(receipt),
            source_refs=_parse_tool_refs(receipt),
            metadata={"idempotency_hit": True},
        )
        self.registry._emit(
            self.context, "tool_call_idempotency_hit", call=call, definition=definition, result=result
        )
        return result

    def _capacity_rejection(self) -> CoreToolResult:
        signal = self.context.cancellation
        return self._rejected(
            "已达到 Tool 并发上限，或调用已取消",
            status="cancelled" if signal and signal.is_set() else "rejected",
        )

    def _reserve_execution(self, definition: ToolDefinition) -> CoreToolResult:
        context = self.context
        global_slot = context.tool_semaphore
        if global_slot is not None and not self.registry._acquire_slot(global_slot, context.cancellation):
            return self._capacity_rejection()
        tool_slot = self.registry._semaphores.get(self.tool_name)
        if tool_slot is not None and not self.registry._acquire_slot(tool_slot, context.cancellation):
            if global_slot is not None:
                global_slot.release()
            return self._capacity_rejection()
        slots = tuple(s for s in (tool_slot, global_slot) if s is not None)
        call = self._call()
        try:
            lease = self.registry._acquire_resource_lease(
                tool_name=self.tool_name,
                definition=definition,
                payload=self.arguments,
                context=context,
            )
        except CoreToolError as exc:
            for slot in slots:
                slot.release()
            return self._rejected(str(exc))
        if definition.resource_key_fields and lease is None:
            for slot in slots:
                slot.release()
            return self._rejected(
                "Tool 资源租约当前由另一个 Worker 持有",
                retryable=True,
                metadata={"resource_key_fields": list(definition.resource_key_fields)},
            )
        started_at, heartbeat = self._start_execution(definition, call, lease)
        try:
            return self._run_handler(definition, call, started_at, heartbeat)
        finally:
            if heartbeat is not None:
                heartbeat.stop()
            for slot in slots:
                slot.release()
            if lease is not None:
                self.registry._release_resource_lease(lease, context=context, call=call, definition=definition)

    def _start_execution(
        self,
        definition: ToolDefinition,
        call: CoreToolCall,
        lease: _ResourceLease | None,
    ) -> tuple[datetime, _ResourceLeaseHeartbeat | None]:
        if lease is not None:
            self.registry._emit(
                self.context,
                "tool_resource_lease_acquired",
                call=call,
                definition=definition,
                extra={
                    "resource_key": lease.resource_key,
                    "lease_id": lease.lease_id,
                    "lease_expires_at": lease.expires_at,
                },
            )
        self.registry._emit(self.context, "tool_call_started", call=call, definition=definition)
        started_at = utc_now()
        if lease is None:
            return started_at, None
        heartbeat = _ResourceLeaseHeartbeat(
            lease=lease,
            lease_seconds=definition.resource_lease_seconds,
            context=self.context,
            registry=self.registry,
            call=call,
            definition=definition,
        )
        heartbeat.start()
        return started_at, heartbeat

    def _run_handler(
        self,
        definition: ToolDefinition,
        call: CoreToolCall,
        started_at: datetime,
        heartbeat: _ResourceLeaseHeartbeat | None,
    ) -> CoreToolResult:
        try:
            raw_output = self.registry._execute_handler(
                tool_name=self.tool_name,
                definition=definition,
                payload=self.arguments,
                context=self.context,
                call=call,
            )
            if heartbeat is not None and heartbeat.lost_event.is_set():
                raise CoreToolError("Tool resource lease was lost during execution")
            result = self._parse_output(raw_output, definition, call, started_at)
            self.registry._save_idempotency_receipt(self.context, result)
            self.registry._emit(self.context, "tool_call_completed", call=call, result=result)
            self._notify_hook(result)
        except Exception as exc:  # noqa: BLE001 - A failed tool produces its own receipt and releases the resource lease.
            record_runtime_failure("tools.invoke", exc)
            result = CoreToolResult(
                call_id=call.call_id,
                tool_name=self.tool_name,
                status="failed",
                error=localize_runtime_error(exc, fallback="Tool 执行失败，请稍后重试。"),
                started_at=started_at,
                completed_at=utc_now(),
            )
            self.registry._emit(self.context, "tool_call_failed", call=call, result=result)
            self._notify_hook(result)
        return result

    def _parse_output(
        self,
        raw_output: Mapping[str, object],
        definition: ToolDefinition,
        call: CoreToolCall,
        started_at: datetime,
    ) -> CoreToolResult:
        output = _parse_tool_mapping(raw_output)
        jsonschema.validate(instance=output, schema=definition.output_schema or {"type": "object"})
        if definition.source_refs_required and not output.get("source_refs"):
            raise CoreToolError("Tool output is missing required source_refs")
        return CoreToolResult(
            call_id=call.call_id,
            tool_name=self.tool_name,
            status="completed",
            output=output,
            started_at=started_at,
            completed_at=utc_now(),
            source_refs=_parse_tool_refs(output),
        )

    def _notify_hook(self, result: CoreToolResult) -> None:
        if self.context.hook_runtime is not None:
            self.context.hook_runtime.run_event(
                "PostToolUse",
                {
                    "run_id": self.context.run_id,
                    "thread_id": self.context.thread_id,
                    "request_id": self.context.request_id,
                    "tool_name": self.tool_name,
                    "call_id": result.call_id,
                    "status": result.status,
                    **(
                        {"output": dict(result.output)}
                        if result.status == "completed"
                        else {"error": result.error}
                    ),
                },
            )


class CoreToolRegistry:
    """Single registry for Agent OS Core tools and Pack-provided adapters."""

    def __init__(
        self,
        *,
        resource_lease_root: Path | None = None,
        resource_lease_store: ResourceLeaseStore | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._tools: dict[str, _RegisteredTool] = {}
        self._semaphores: dict[str, Semaphore] = {}
        self._rate_windows: dict[tuple[str, str], deque[float]] = {}
        self._lock = RLock()
        self.resource_lease_root = Path(resource_lease_root) if resource_lease_root else None
        self.resource_lease_store = resource_lease_store or build_resource_lease_store(
            settings=settings,
            resource_lease_root=self.resource_lease_root,
        )

    def register(
        self,
        definition: ToolDefinition,
        handler: _ToolHandler,
    ) -> None:
        name = definition.name.strip()
        if not name:
            raise ValueError("tool name is required")
        normalized = definition.model_copy(
            update={
                "name": name,
                "namespace": definition.namespace or "core",
            }
        )
        with self._lock:
            self._require_new_name(name, "core tool")
            self._tools[name] = _RegisteredTool(
                definition=normalized,
                handler=handler,
            )
            if normalized.max_concurrency is not None:
                self._semaphores[name] = Semaphore(normalized.max_concurrency)

    def _require_new_name(self, name: str, category: str) -> None:
        # Extensions must reject duplicates before loading code. Registration
        # checks again while holding the lock to serialize concurrent writers.
        if name in self._tools:
            raise ValueError(f"duplicate {category}: {name}")

    def definitions(self) -> list[ToolDefinition]:
        with self._lock:
            return [item.definition for item in self._tools.values()]

    def definition(self, name: str) -> ToolDefinition:
        try:
            return self._tools[name].definition
        except KeyError as exc:
            raise CoreToolError(f"unknown Core Tool: {name}") from exc

    def invoke(
        self,
        *,
        tool_name: str,
        arguments: dict[str, object] | None,
        context: CoreToolContext,
        graph_revision: int | None = None,
        node_id: str | None = None,
    ) -> CoreToolResult:
        invocation = _ToolInvocation(
            registry=self,
            context=context,
            tool_name=tool_name,
            arguments=arguments if arguments is not None else {},
            graph_revision=graph_revision,
            node_id=node_id,
        )
        return invocation.dispatch()

    @staticmethod
    def _acquire_slot(semaphore: Semaphore, cancellation: Event | None) -> bool:
        deadline = monotonic() + 30.0
        while monotonic() < deadline:
            if cancellation is not None and cancellation.is_set():
                return False
            if semaphore.acquire(timeout=0.1):
                return True
        return False

    def _execute_handler(
        self,
        *,
        tool_name: str,
        definition: ToolDefinition,
        payload: dict[str, object],
        context: CoreToolContext,
        call: CoreToolCall,
    ) -> dict[str, object]:
        registered = self._tools[tool_name]
        for attempt in range(definition.max_retries + 1):
            try:
                if definition.timeout_seconds is None:
                    return registered.handler(payload, context)
                executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="cognitrade-tool",
                )
                future = executor.submit(copy_context().run, registered.handler, payload, context)
                try:
                    return future.result(timeout=definition.timeout_seconds)
                except FutureTimeoutError as exc:
                    future.cancel()
                    if context.cancellation is not None:
                        context.cancellation.set()
                    raise TimeoutError(
                        f"Tool timed out after {definition.timeout_seconds}s"
                    ) from exc
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:  # noqa: BLE001 - Each external handler has a separate cancellation and retry budget.
                record_runtime_failure("tools.attempt", exc)
                failure = exc
                if attempt >= definition.max_retries or (
                    context.cancellation is not None and context.cancellation.is_set()
                ):
                    break
                self._emit(context, "tool_call_retry", call=call, definition=definition)
        else:
            raise CoreToolError("Tool execution exhausted retry policy")
        raise failure

    @staticmethod
    def _approval_id(
        *,
        context: CoreToolContext,
        tool_name: str,
        node_id: str | None,
    ) -> str:
        import hashlib

        identity = f"{context.run_id}:{node_id or f'core_tool:{tool_name}'}:{tool_name}:{context.idempotency_key or ''}"
        return f"approval_{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]}"

    def _request_tool_approval(
        self,
        *,
        context: CoreToolContext,
        tool_name: str,
        arguments: dict[str, object],
        graph_revision: int | None,
        node_id: str | None,
    ) -> str:
        if context.approval_store is None:
            raise CoreToolError("approval store is not configured")
        approval_node_id = node_id or f"core_tool:{tool_name}"
        approval_id = self._approval_id(
            context=context,
            tool_name=tool_name,
            node_id=approval_node_id,
        )
        existing = context.approval_store.get(approval_id)
        if existing is None:
            context.approval_store.request(
                run_id=context.run_id,
                node_id=approval_node_id,
                capability=tool_name,
                reason=f"Core Tool {tool_name} 需要人工审批。",
                approval_id=approval_id,
                graph_revision=graph_revision,
                user_id=context.user_id,
                tenant_id=context.tenant_id,
            )
        return approval_id

    def _approval_required(
        self,
        *,
        context: CoreToolContext,
        tool_name: str,
        arguments: dict[str, object],
        graph_revision: int | None,
        node_id: str | None,
        approval_id: str,
    ) -> CoreToolResult:
        call = CoreToolCall(
            tool_name=tool_name,
            arguments=dict(arguments),
            actor=context.actor,
            run_id=context.run_id,
            thread_id=context.thread_id,
            request_id=context.request_id,
            graph_revision=graph_revision,
            node_id=node_id or f"core_tool:{tool_name}",
            idempotency_key=context.idempotency_key,
        )
        result = CoreToolResult(
            call_id=call.call_id,
            tool_name=tool_name,
            status="waiting_approval",
            error="Tool 正在等待人工审批",
            retryable=True,
            metadata={"approval_id": approval_id},
        )
        self._emit(context, "tool_call_waiting_approval", call=call, result=result)
        return result

    def _emit(
        self,
        context: CoreToolContext,
        event_type: str,
        *,
        call: CoreToolCall,
        definition: ToolDefinition | None = None,
        result: CoreToolResult | None = None,
        extra: dict[str, object] | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "event_type": event_type,
            "tool_name": call.tool_name,
            "call_id": call.call_id,
            "actor": call.actor,
            "run_id": call.run_id,
            "thread_id": call.thread_id,
            "request_id": call.request_id,
            "graph_revision": call.graph_revision,
            "node_id": call.node_id,
            "arguments": redact_arguments(call.arguments),
            "idempotency_key": call.idempotency_key,
        }
        if definition is not None:
            payload["side_effect_level"] = definition.side_effect_level
            payload["tool_version"] = definition.version
            payload["permissions"] = list(definition.permissions)
        if result is not None:
            payload["status"] = result.status
            payload["error"] = result.error
            payload["source_refs"] = result.source_refs
            payload["metadata"] = result.metadata
        if extra:
            payload.update(extra)
        with self._lock:
            payload["turn_id"] = context.turn_id
            payload["sequence"] = 0
            payload = EventEnvelope.model_validate(payload).model_dump(mode="json")
            payload = append_canonical_event(
                context.run_root / "execution_events.jsonl",
                payload,
            )
        if context.event_callback is not None:
            context.event_callback(payload)

    def _acquire_rate_slot(
        self,
        tool_name: str,
        definition: ToolDefinition,
        context: CoreToolContext,
    ) -> bool:
        limit = definition.rate_limit_per_minute
        if limit is None:
            return True
        key = (tool_name, context.rate_limit_key or context.run_id)
        now = monotonic()
        with self._lock:
            window = self._rate_windows.setdefault(key, deque())
            while window and now - window[0] >= 60.0:
                window.popleft()
            if len(window) >= limit:
                return False
            window.append(now)
            return True

    def _acquire_resource_lease(
        self,
        *,
        tool_name: str,
        definition: ToolDefinition,
        payload: dict[str, object],
        context: CoreToolContext,
    ) -> _ResourceLease | None:
        fields = [str(field).strip() for field in definition.resource_key_fields if str(field).strip()]
        if not fields:
            return None
        values: dict[str, object] = {}
        for field in fields:
            if field in payload:
                values[field] = payload[field]
            elif field == "run_id":
                values[field] = context.run_id
            elif field == "thread_id":
                values[field] = context.thread_id
            elif field == "tenant_id":
                values[field] = context.tenant_id
            else:
                raise CoreToolError(f"Tool resource key field is missing: {field}")
        resource_key = json.dumps(
            {"tool": tool_name, "namespace": definition.namespace, "values": values},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        store = self.resource_lease_store
        if store is None:
            store = FileResourceLeaseStore(
                self.resource_lease_root or (Path(context.run_root).parent / ".tool_resource_leases")
            )
        metadata = {
            "tool_name": tool_name,
            "run_id": context.run_id,
            "thread_id": context.thread_id,
            "worker_id": str(context.worker_id or context.run_id),
        }
        try:
            record = store.acquire(
                resource_key=resource_key,
                metadata=metadata,
                lease_seconds=definition.resource_lease_seconds,
            )
        except ResourceLeaseStoreError as exc:
            raise CoreToolError(str(exc)) from exc
        return _ResourceLease(store=store, record=record) if record is not None else None

    def _release_resource_lease(
        self,
        lease: _ResourceLease,
        *,
        context: CoreToolContext,
        call: CoreToolCall,
        definition: ToolDefinition,
    ) -> None:
        released = False
        try:
            released = lease.store.release(lease.record)
        except ResourceLeaseStoreError:
            released = False
        self._emit(
            context,
            "tool_resource_lease_released",
            call=call,
            definition=definition,
            extra={
                "resource_key": lease.resource_key,
                "lease_id": lease.lease_id,
                "lease_released": released,
            },
        )

    @staticmethod
    def _idempotency_path(context: CoreToolContext, tool_name: str) -> Path | None:
        if not context.idempotency_key:
            return None
        digest = re.sub(
            r"[^A-Za-z0-9_.-]+",
            "_",
            f"{tool_name}:{context.idempotency_key}",
        )
        return context.run_root / "tool_idempotency" / f"{digest[:240]}.json"

    def _load_idempotency_receipt(
        self,
        context: CoreToolContext,
        tool_name: str,
    ) -> dict[str, object] | None:
        path = self._idempotency_path(context, tool_name)
        if path is None:
            return None
        payload = read_json(path)
        return _parse_tool_mapping(payload.get("output")) if isinstance(payload, dict) else None

    def _save_idempotency_receipt(
        self,
        context: CoreToolContext,
        result: CoreToolResult,
    ) -> None:
        path = self._idempotency_path(context, result.tool_name)
        if path is None or result.status != "completed":
            return
        write_json(
            path,
            {
                "tool_name": result.tool_name,
                "idempotency_key": context.idempotency_key,
                "output": result.output,
            },
        )


def build_core_tool_registry(
    *,
    settings: Settings | None = None,
    resource_lease_store: ResourceLeaseStore | None = None,
    resource_lease_root: Path | None = None,
) -> CoreToolRegistry:
    from research_system.runtime.core.builtin_tools import register_builtin_tools

    registry = CoreToolRegistry(
        settings=settings,
        resource_lease_store=resource_lease_store,
        resource_lease_root=resource_lease_root,
    )
    register_builtin_tools(registry)
    return registry


def register_domain_pack_tools(
    registry: CoreToolRegistry, pack_registry: _PackTools,
) -> CoreToolRegistry:
    """Adapt installed Pack Tool contracts into the shared Registry."""
    for manifest in pack_registry.list():
        for pack_tool in pack_registry.tool_definitions(domain_id=manifest.domain_id):
            name = str(pack_tool.name).strip()
            if not name:
                continue
            registry._require_new_name(name, "Tool Registry name")
            implementation = str(pack_tool.implementation or "").strip()
            if not implementation:
                raise ValueError(f"Pack tool has no implementation: {manifest.domain_id}:{name}")
            handler = pack_registry.resolve_callable(
                domain_id=manifest.domain_id,
                implementation=implementation,
            )
            registry.register(
                ToolDefinition(
                    name=name,
                    namespace="pack",
                    version=pack_tool.version,
                    description=pack_tool.description,
                    input_schema=pack_tool.input_schema,
                    output_schema=pack_tool.output_schema,
                    permissions=pack_tool.permissions,
                    side_effect_level=pack_tool.side_effect_level,
                    parallel_safe=pack_tool.parallel_safe,
                    max_concurrency=pack_tool.max_concurrency,
                    timeout_seconds=pack_tool.timeout_seconds,
                    max_retries=pack_tool.max_retries,
                    requires_approval=pack_tool.requires_approval,
                    idempotency_required=pack_tool.idempotency_required,
                    rate_limit_per_minute=pack_tool.rate_limit_per_minute,
                    source_refs_required=pack_tool.source_refs_required,
                    allowed_callers=list(pack_tool.allowed_callers),
                ),
                handler,
            )
    return registry


def register_mcp_tools(
    registry: CoreToolRegistry,
    *,
    settings: Settings | None = None,
    source_registry: McpSourceRegistry | None = None,
) -> CoreToolRegistry:
    """Register explicitly configured MCP tools in the canonical Tool Registry."""
    from research_system.adapters.vendors.mcp_source_registry import McpSourceRegistry
    from research_system.runtime.core.mcp_tool_adapter import invoke_mcp_tool

    sources = source_registry or McpSourceRegistry(settings=settings)
    for server in sources.list_all():
        for mcp_tool in server.tools:
            tool_name = f"mcp.{server.id}.{mcp_tool.name}"
            registry._require_new_name(tool_name, "MCP Tool Registry name")
            side_effect: Literal["read_only", "write_external"] = (
                "read_only" if mcp_tool.read_only else "write_external"
            )
            permission = f"mcp:server:{server.id}"

            def handler(
                arguments: dict[str, object],
                context: CoreToolContext,
                *,
                source: McpServerSource = server,
                name: str = mcp_tool.name,
            ) -> dict[str, object]:
                output = invoke_mcp_tool(
                    server_source=source,
                    tool_name=name,
                    arguments=arguments,
                    timeout_seconds=source.timeout_seconds,
                    cancellation=context.cancellation,
                )
                payload = dict(output)
                refs = _parse_tool_refs(payload)
                refs.append(
                    {
                        "type": "mcp_tool",
                        "server_id": source.id,
                        "tool_name": name,
                    }
                )
                payload["source_refs"] = refs
                return payload

            registry.register(
                ToolDefinition(
                    name=tool_name,
                    namespace="external",
                    description=mcp_tool.summary or f"MCP tool {server.id}/{mcp_tool.name}",
                    input_schema=mcp_tool.input_json_schema or {"type": "object"},
                    output_schema=mcp_tool.output_json_schema or {"type": "object"},
                    permissions=[permission],
                    side_effect_level=side_effect,
                    timeout_seconds=server.timeout_seconds,
                    requires_approval=not mcp_tool.read_only,
                    idempotency_required=not mcp_tool.read_only,
                    source_refs_required=True,
                    allowed_callers=["subagent"],
                ),
                handler,
            )
    return registry


def _parse_limit(value: Any, default: int, maximum: int) -> int:
    # JSON Schema allows integer-valued floats. Slice bounds require int.
    return min(max(int(value or default), 1), maximum)


def _parse_tool_mapping(value: Any) -> dict[str, object]:
    # Direct extension calls may supply the same key/value pairs as dict().
    return dict(value or {})


def _parse_tool_refs(output: Mapping[str, Any]) -> list[dict[str, object]]:
    # Keep a separate list so attaching MCP provenance cannot mutate the provider's response.
    return list(output.get("source_refs") or [])


def inspect_artifacts(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    board = context.artifact_board
    if board is None:
        return {"artifacts": []}
    artifact_id = str(arguments.get("artifact_id") or "").strip()
    if artifact_id:
        artifact = board.get(artifact_id)
        return {"artifacts": [artifact.model_dump(mode="json")] if artifact else []}
    artifacts = board.list_artifacts(
        run_id=context.run_id,
        artifact_type=str(arguments.get("artifact_type") or "").strip() or None,
        status="active",
    )
    limit = _parse_limit(arguments.get("limit"), 20, 100)
    return {"artifacts": [item.model_dump(mode="json") for item in artifacts[-limit:]]}


def query_memory(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    if context.memory_store is None:
        return {"memories": []}
    query = str(arguments.get("query") or "").strip() or None
    layer = str(arguments.get("layer") or "").strip() or None
    records = context.memory_store.list(
        layer=cast(MemoryLayer | None, layer),
        domain_id=str(arguments.get("domain_id") or "").strip() or None,
        status="verified",
        tenant_id=context.tenant_id,
        user_id=context.user_id,
        thread_id=context.thread_id,
        query=query,
    )
    limit = _parse_limit(arguments.get("limit"), 20, 100)
    return {
        "retrieval": {
            "mode": "lexical_ranked",
            "query": query,
        },
        "memories": [item.model_dump(mode="json") for item in records[:limit]],
    }


def inspect_graph(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    graph = context.graph_supplier() if context.graph_supplier is not None else None
    return graph or {"mode": "core", "graph": None}


def request_intake(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    resolver = context.request_intake_supplier
    if resolver is None:
        raise CoreToolError("no RequestIntake resolver is registered")
    from research_system.schemas.protocol import RequestEnvelope

    request_payload = parse_required_record(arguments.get("request"), lambda: CoreToolError("request intake requires a serialized RequestEnvelope"))
    request = RequestEnvelope.model_validate(request_payload)
    decision = resolver(
        request,
        runtime_context=_parse_tool_mapping(arguments.get("runtime_context")),
    )
    return {"decision": decision.model_dump(mode="json")}


def followup_task(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    if context.followup_task_handler is None:
        raise CoreToolError("followup_task is unavailable outside a TurnRunner context")
    request = FollowupTaskRequest.model_validate(arguments)
    return context.followup_task_handler(request).model_dump(mode="json")


def run_status(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    state = read_json(context.run_root / "main_agent_state.json")
    if state is None:
        state = read_json(context.run_root / "run_state.json") or {
            "run_id": context.run_id,
            "status": "running",
        }
    # Preserve the JSON object's original keys and dict() errors for malformed files.
    return dict(cast(Mapping[str, object], state))


def read_file(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    path = _resolve_workspace_path(str(arguments.get("path") or ""), context)
    max_chars = _parse_limit(arguments.get("max_chars"), 200_000, 1_000_000)
    content = path.read_text(encoding="utf-8")[:max_chars]
    return {
        "path": str(path),
        "content": content,
        "truncated": len(content) >= max_chars,
        "source_refs": [{"type": "file", "id": str(path)}],
    }


def search_files(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    query = str(arguments.get("query") or "")
    root = _resolve_workspace_path(str(arguments.get("path") or "."), context)
    limit = _parse_limit(arguments.get("limit"), 50, 100)
    matches: list[_FileMatch] = []
    candidates = [root] if root.is_file() else root.rglob("*")
    for path in candidates:
        if not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            # A disappearing path or a non-text file does not abort the other matches.
            record_runtime_failure("tools.file_search", exc)
            continue
        for line_number, line in enumerate(lines, start=1):
            if query.lower() in line.lower():
                matches.append({"path": str(path), "line": line_number, "text": line[:2_000]})
                if len(matches) >= limit:
                    return {"matches": matches}
    return {"matches": matches}


def invoke_skill(arguments: dict[str, object], context: CoreToolContext) -> dict[str, object]:
    skill_name = str(arguments.get("skill_name") or "").strip()
    if not skill_name:
        raise CoreToolError("skill_name is required")
    runtime = context.skill_runtime
    if runtime is None:
        raise CoreToolError(
            "未注册 Core Skill runtime；请安装或显式注入受治理的 Skill"
        )
    result = runtime.run(skill_name, **_parse_tool_mapping(arguments.get("arguments")))
    return {
        "result": _parse_tool_mapping(result),
        "source_refs": [{"type": "skill", "id": skill_name}],
    }


def _resolve_workspace_path(raw_path: str, context: CoreToolContext) -> Path:
    candidate = Path(raw_path or ".")
    if not candidate.is_absolute():
        base = Path(context.settings.workspace_root if context.settings is not None else context.run_root)
        candidate = base / candidate
    resolved = candidate.resolve()
    allowed_roots = [Path(context.run_root).resolve()]
    if context.settings is not None:
        allowed_roots.append(Path(context.settings.workspace_root).resolve())
    if not any(root == resolved or root in resolved.parents for root in allowed_roots):
        raise CoreToolError(f"file path is outside Agent OS workspace roots: {resolved}")
    if not resolved.exists():
        raise CoreToolError(f"file path does not exist: {resolved}")
    return resolved


def redact_arguments(arguments: dict[str, object]) -> dict[str, object]:
    redacted: dict[str, object] = {}
    for key, value in arguments.items():
        if re.search(r"token|secret|password|api[_-]?key", str(key), re.IGNORECASE):
            redacted[key] = "<redacted>"
        else:
            sanitized = _redact_event_value(value)
            encoded = json.dumps(
                sanitized,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > 32 * 1024:
                redacted[key] = {
                    "_event_payload_omitted": True,
                    "kind": type(value).__name__,
                    "size_bytes": len(encoded),
                    "sha256": hashlib.sha256(encoded).hexdigest(),
                    **(
                        {"keys": sorted(str(item) for item in value)[:100]}
                        if isinstance(value, dict)
                        else {"item_count": len(value)}
                        if isinstance(value, (list, tuple))
                        else {}
                    ),
                }
            else:
                redacted[key] = _truncate_event_strings(sanitized)
    return redacted


def _redact_event_value(value: object) -> object:
    match value:
        case dict():
            return {
                str(key): (
                    "<redacted>"
                    if re.search(r"token|secret|password|api[_-]?key", str(key), re.IGNORECASE)
                    else _redact_event_value(item)
                )
                for key, item in value.items()
            }
        case list() | tuple():
            return [_redact_event_value(item) for item in value]
        case _:
            return value


def _truncate_event_strings(value: object) -> object:
    match value:
        case dict():
            return {str(key): _truncate_event_strings(item) for key, item in value.items()}
        case list():
            return [_truncate_event_strings(item) for item in value]
        case str() if len(value) > 2_000:
            return f"{value[:2_000]}…"
        case _:
            return value


__all__ = [
    "CoreToolContext",
    "CoreToolError",
    "CoreToolRegistry",
    "ToolRegistry",
    "build_core_tool_registry",
    "register_domain_pack_tools",
    "register_mcp_tools",
]

ToolRegistry = CoreToolRegistry
