from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from research_system.configuration import Settings
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.core.main_agent_planner import MainAgentPlanRole
from research_system.runtime.core.tool_registry import (
    CoreToolContext,
    CoreToolRegistry,
    build_core_tool_registry,
)
from research_system.runtime.event_store import (
    append_canonical_event,
    record_runtime_failure,
)
from research_system.runtime.follow_up import FollowUpRuntime
from research_system.runtime.hooks import HookRuntime, StopHookInput, StopHookOutcome
from research_system.runtime.presentation.display import localize_runtime_error
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.runtime.storage.runs.run_store import RunStore
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.core_runtime import (
    AgentTurnResponse,
    CoreToolResult,
    MainAgentRunResult,
    MainAgentState,
    RequestIntakeDecision,
)
from research_system.schemas.events import EventEnvelope
from research_system.schemas.protocol import RequestEnvelope
from research_system.schemas.state_machine import RunStatus
from research_system.schemas.tools import ToolDefinition
from research_system.schemas.turn_runtime import TurnConfig

if TYPE_CHECKING:
    from research_system.services.memory.layers import LayeredMemoryStore


_EventCallback = Callable[[dict[str, Any]], None]


class _CompletionProvider(Protocol):
    def complete(self, *, system_prompt: str, user_prompt: str, temperature: float) -> str: ...


def provider_available(provider: object) -> bool:
    """Injected providers can be attached before their completion service is ready."""
    return provider.available if isinstance(provider, CodexProvider) else bool(
        provider is not None and getattr(provider, "available", False)
    )


def _completion_method(provider: object) -> Callable[..., str] | None:
    method: Callable[..., str] | None
    if isinstance(provider, CodexProvider):
        method = provider.complete
    else:
        # Progress and synthesis also support external tool-only providers.
        external = getattr(provider, "complete", None)
        method = external if callable(external) else None
    return method


def utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_json_object(raw: object) -> dict[str, object] | None:
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index >= 0:
        try:
            payload, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            # An earlier brace in model commentary need not begin the actual object.
            index = text.find("{", index + 1)
        else:
            # The default decoder can only produce an object when starting at '{'.
            return cast(dict[str, object], payload)
    return None


@dataclass(frozen=True)
class _PromptRows:
    keys: tuple[str, ...]
    limit: int
    text_limit: int
    omitted_key: str

    def compact(self, rows: list[object]) -> list[object]:
        result: list[object] = []
        for row in rows[: self.limit]:
            if isinstance(row, dict):
                result.append(
                    {
                        key: str(row[key])[: self.text_limit] if isinstance(row[key], str) else row[key]
                        for key in self.keys
                        if key in row
                    }
                )
            else:
                result.append(str(row)[: self.text_limit])
        if len(rows) > self.limit:
            result.append({self.omitted_key: len(rows) - self.limit})
        return result


_EVIDENCE = _PromptRows(
    ("title", "dimension", "source", "status", "summary", "symbol"),
    12,
    200,
    "omitted_evidence_count",
)
_FACTORS = _PromptRows(
    ("name", "title", "dimension", "symbol", "score", "signal", "status", "summary", "conclusion"),
    15,
    250,
    "omitted_factors_count",
)
_FAILED = _PromptRows(
    ("ticker", "symbol", "name", "weight", "status", "reason", "critical_count", "quality_status"),
    15,
    200,
    "omitted_failed_count",
)


def _parse_report_facts(report: Mapping[str, object]) -> dict[str, object]:
    compact = dict(report or {})
    evidence = compact.get("evidence")
    if isinstance(evidence, list):
        compact["evidence"] = _EVIDENCE.compact(evidence)
    assessment = compact.get("assessment")
    if isinstance(assessment, dict):
        retained = {key: value for key, value in assessment.items() if key not in {"factors", "failed"}}
        for key, projection in (("factors", _FACTORS), ("failed", _FAILED)):
            rows = assessment.get(key)
            if isinstance(rows, list):
                retained[key] = projection.compact(rows)
        compact["assessment"] = retained
    return compact


def _parse_constituent(row: Mapping[str, object]) -> dict[str, object]:
    raw_entry = row.get("raw")
    raw = raw_entry if isinstance(raw_entry, dict) else {}
    dimensions = raw.get("dimensions")
    basic = dimensions.get("0_basic") if dimensions else None
    data = (basic.get("data") if basic else None) or {}
    summary = row.get("synthesis")
    synthesis = summary if isinstance(summary, dict) else {}
    review = row.get("self_review")
    return {
        "symbol": row.get("symbol") or raw.get("ticker"),
        "name": synthesis.get("name") or data.get("name"),
        "industry": data.get("industry"),
        "report_allowed": row.get("report_allowed"),
        "quality_status": row.get("quality_status"),
        "critical_count": review.get("critical_count") if isinstance(review, dict) else None,
        "overall_score": synthesis.get("overall_score"),
        "verdict_label": synthesis.get("verdict_label"),
        "verdict_detail": synthesis.get("verdict_detail"),
    }


def _parse_artifact_rows(rows: Iterable[object] | None) -> Iterator[dict[str, object]]:
    return (row for row in list(rows or []) if isinstance(row, dict))


def _parse_synthesis(raw: object, raise_on_error: bool) -> dict[str, object] | None:
    payload = _parse_json_object(raw)
    if payload is None:
        if raise_on_error:
            raise ValueError("research_synthesis_invalid_json")
        return None
    conclusion = str(payload.get("conclusion") or "").strip()
    assistant_message = str(payload.get("assistant_message") or conclusion).strip()
    follow_up = [
        str(item).strip()[:500]
        for item in list(cast(Iterable[object], payload.get("follow_up") or []))
        if str(item).strip()
    ][:5]
    if not conclusion or not assistant_message:
        if raise_on_error:
            raise ValueError("research_synthesis_missing_required_fields")
        return None
    return {
        "conclusion": conclusion[:2_000],
        "assistant_message": assistant_message[:4_000],
        "follow_up": follow_up,
    }


@dataclass(frozen=True)
class _RequestRoute:
    agent: MainAgent
    root: Path
    request: RequestEnvelope
    run_id: str
    thread_id: str
    event_callback: _EventCallback | None

    def begin(self) -> None:
        control_path = self.root / "execution_control.json"
        if not control_path.exists():
            write_json(
                control_path,
                {
                    "pause_requested": False,
                    "cancel_requested": False,
                    "updated_at": utc_now().isoformat(),
                },
            )
        existing = read_json(self.root / "main_agent_state.json")
        if isinstance(existing, dict):
            state = MainAgentState.model_validate(existing).model_copy(
                update={
                    "status": "running",
                    "mode": "core",
                    "intent": self.request.intent,
                    "request_kind": "conversation",
                    "clarification_question": None,
                    "missing_fields": [],
                    "error": None,
                    "updated_at": utc_now(),
                }
            )
        else:
            state = MainAgentState(
                run_id=self.run_id,
                thread_id=self.thread_id,
                request_id=self.request.request_id,
                status="running",
                mode="core",
                intent=self.request.intent,
                request_kind="conversation",
                tool_loop_limit=self.agent._tool_loop_limit(),
            )
        self.agent._persist_state(self.root, state)
        self.agent._emit(
            self.root,
            self.event_callback,
            "main_agent_started",
            run_id=self.run_id,
            thread_id=self.thread_id,
            request_id=self.request.request_id,
            intent=self.request.intent,
            mode="core",
            phase="route",
            message="Main Agent started evaluating the request.",
        )
        self.agent._emit(
            self.root,
            self.event_callback,
            "main_agent_route_started",
            run_id=self.run_id,
            thread_id=self.thread_id,
            request_id=self.request.request_id,
            actor="main_agent",
            message="Main Agent is deciding whether to answer, use a Core Tool, or enter Graph Mode.",
        )

    def publish(self, decision: RequestIntakeDecision) -> None:
        write_json(
            self.root / "agent_os_request.json",
            {
                "run_id": self.run_id,
                "thread_id": self.thread_id,
                "request": self.request.model_dump(mode="json"),
                "mode": decision.recommended_mode,
                "request_intake": decision.model_dump(mode="json"),
                "route_owner": "main_agent",
            },
        )
        self.agent._emit(
            self.root,
            self.event_callback,
            "main_agent_route_decided",
            run_id=self.run_id,
            thread_id=self.thread_id,
            request_id=self.request.request_id,
            actor="main_agent",
            mode=decision.recommended_mode,
            request_kind=decision.request_kind,
            intent=decision.intent,
            domain_id=decision.domain_id,
            confidence=decision.confidence,
            message=(
                "Main Agent selected Graph Mode."
                if decision.request_kind == "domain_task"
                else "Main Agent selected the Core Agent Loop."
            ),
        )


@dataclass(frozen=True)
class _BlockedTurn:
    agent: MainAgent
    state: MainAgentState
    message: str | None
    root: Path
    callback: _EventCallback | None

    def record(
        self,
        decision: StopHookOutcome,
        max_iterations: int,
        follow_up: FollowUpRuntime | None,
    ) -> tuple[MainAgentState, bool]:
        iteration = self.state.hook_iteration + 1
        fragments = [decision.block_reason or "The stop hook requested more work."]
        fragments.extend(fragment.text for fragment in decision.continuation_fragments)
        reason = "; ".join(item for item in fragments if str(item).strip()).strip()
        operation = f"stop-hook:{self.state.run_id}:{iteration}"
        continuation = {
            "source": "stop_hook",
            "operation_id": operation,
            "reason": reason,
            "hook_iteration": iteration,
        }
        blocked = iteration > max_iterations
        if blocked:
            state = self.state.model_copy(
                update={
                    "status": "gated",
                    "stop_hook_active": True,
                    "hook_iteration": iteration,
                    "continuation": continuation,
                    "assistant_message": self.message,
                    "error": "StopHook 继续执行次数已达到上限。",
                    "updated_at": utc_now(),
                }
            )
        else:
            if follow_up is not None:
                follow_up.set_stop_hook_state(
                    active=True, iteration=iteration, continuation=continuation
                )
                follow_up.enqueue(
                    source="hook",
                    kind="hook_prompt",
                    text=reason,
                    operation_id=str(continuation["operation_id"]),
                )
            state = self.state.model_copy(
                update={
                    "status": "running",
                    "stop_hook_active": True,
                    "hook_iteration": iteration,
                    "follow_up_count": self.state.follow_up_count + 1,
                    "continuation": continuation,
                    "transcript": self.agent._trim_transcript(
                        [
                            *self.state.transcript,
                            {"role": "assistant", "content": self.message},
                        ]
                    ),
                    "updated_at": utc_now(),
                }
            )
        self.agent._persist_state(self.root, state)
        self.agent._emit(
            self.root,
            self.callback,
            "stop_hook_limit_exceeded" if blocked else "stop_hook_blocked",
            run_id=state.run_id,
            thread_id=state.thread_id,
            request_id=state.request_id,
            turn_id=self.agent._event_turn_ids.get(state.run_id),
            mode=state.mode,
            hook_iteration=iteration,
            **(
                {"max_stop_continuations": max_iterations}
                if blocked
                else {"reason": reason}
            ),
        )
        return state, not blocked


def _answer_with_tools(
    tools: CoreToolRegistry,
    query: str,
    normalized: str,
    context: CoreToolContext,
    tool_results: list[CoreToolResult],
) -> str | None:
    if "run status" in normalized or "运行状态" in query or "任务状态" in query:
        result = tools.invoke(
            tool_name="core.run.status",
            arguments={},
            context=context,
        )
        tool_results.append(result)
        if result.status == "completed":
            return f"当前 Agent OS 运行状态：{result.output.get('status', 'unknown')}。"
    file_match = re.search(
        r"(?:read file|读取文件)\s+(.+)$", query, flags=re.IGNORECASE
    )
    if file_match:
        result = tools.invoke(
            tool_name="core.file.read",
            arguments={"path": file_match.group(1).strip()},
            context=context,
        )
        tool_results.append(result)
        if result.status == "completed":
            return str(result.output.get("content") or "")
        return localize_runtime_error(
            result.error, fallback="无法读取文件，请稍后重试。"
        )
    search_match = re.search(
        r"(?:search files|搜索文件)\s+(.+)$", query, flags=re.IGNORECASE
    )
    if search_match:
        result = tools.invoke(
            tool_name="core.file.search",
            arguments={"query": search_match.group(1).strip()},
            context=context,
        )
        tool_results.append(result)
        if result.status == "completed":
            matches = result.output.get("matches") or []
            return f"找到 {len(matches)} 个匹配项：{matches}"
        return localize_runtime_error(
            result.error, fallback="无法搜索文件，请稍后重试。"
        )
    skill_match = re.search(
        r"(?:invoke skill|调用 skill|调用技能)\s+([A-Za-z0-9_.-]+)",
        query,
        flags=re.IGNORECASE,
    )
    if skill_match:
        result = tools.invoke(
            tool_name="core.skill.invoke",
            arguments={"skill_name": skill_match.group(1)},
            context=context,
        )
        tool_results.append(result)
        if result.status == "completed":
            return f"Skill {skill_match.group(1)} 已完成：{result.output.get('result')}"
        return localize_runtime_error(
            result.error, fallback="无法调用 Skill，请稍后重试。"
        )
    return None


class MainAgent:
    """The single user-facing Agent OS agent for Core Agent Loop execution."""

    def __init__(
        self,
        *,
        settings: Settings,
        run_store: RunStore,
        memory_store: LayeredMemoryStore | None,
        llm_provider: _CompletionProvider | None = None,
        tool_registry: CoreToolRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.run_store = run_store
        self.memory_store = memory_store
        self.llm_provider = llm_provider
        self.tools = tool_registry or build_core_tool_registry()
        self._event_lock = RLock()
        self._event_turn_ids: dict[str, str] = {}

    def route(
        self,
        *,
        request: RequestEnvelope,
        run_id: str,
        thread_id: str,
        intake_resolver: Callable[..., RequestIntakeDecision],
        runtime_context: dict[str, object] | None = None,
        event_callback: _EventCallback | None = None,
    ) -> RequestIntakeDecision:
        """Let the Main Agent own the first route decision for every request.

        RequestIntake is invoked through a governed Core Tool so the Pack
        catalog is an input to the Main Agent, rather than a pre-router in
        AgentOS.
        """
        paths = self.run_store.load_run_paths(run_id)
        board = ArtifactBoard(paths.artifact_board)
        board.bind_thread(thread_id)
        route = _RequestRoute(self, paths.root, request, run_id, thread_id, event_callback)
        route.begin()
        context = CoreToolContext(
            run_id=run_id,
            thread_id=thread_id,
            request_id=request.request_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            run_root=paths.root,
            actor="main_agent",
            artifact_board=board,
            memory_store=self.memory_store,
            settings=self.settings,
            request_intake_supplier=intake_resolver,
            event_callback=event_callback,
            allowed_tools=frozenset({"core.request.intake"}),
        )
        result = self.tools.invoke(
            tool_name="core.request.intake",
            arguments={
                "request": request.model_dump(mode="json"),
                "runtime_context": runtime_context if runtime_context is not None else {},
            },
            context=context,
        )
        if result.status != "completed":
            decision = RequestIntakeDecision(
                status="accepted",
                request_kind="conversation",
                recommended_mode="core",
                intent="core.conversation.answer",
                candidate_capabilities=["core.conversation.answer"],
                confidence=0.0,
                trace={"source": "main_agent_route_fallback", "error": result.error},
            )
        else:
            payload = result.output.get("decision")
            if not isinstance(payload, dict):
                raise RuntimeError("core.request.intake returned no decision")
            decision = RequestIntakeDecision.model_validate(payload)
        decision = self._materialize_intake_clarification(
            request=request,
            decision=decision,
        )
        route.publish(decision)
        return decision

    def observe_graph_progress(self, facts: dict[str, object]) -> dict[str, str] | None:
        """Ask the Main Agent for a short Chinese status update from runtime facts."""
        provider = self.llm_provider
        if not provider_available(provider):
            return None
        complete = _completion_method(provider)
        if complete is None:
            return None
        prompt = json.dumps(facts, ensure_ascii=False, default=str)[:24_000]
        try:
            raw = complete(
                system_prompt=(
                    "你是 Cognitrade Agent OS 的 Main Agent。"
                    "你收到的是已经发生的 Tool 或 Subagent 运行事实。"
                    "请只根据这些事实，用中文生成一条面向用户的公开进度摘要。"
                    "不要输出隐藏思维链、猜测或未发生的结果。"
                    "只返回 JSON：{\"current\":\"当前事实\",\"next\":\"下一步实际动作\"}。"
                ),
                user_prompt=f"运行事实：\n{prompt}",
                temperature=0.2,
            )
        except Exception as exc:  # noqa: BLE001 - Provider I/O for an optional progress message must not stop the run.
            record_runtime_failure("agent.progress", exc)
            return None
        payload = _parse_json_object(raw)
        if payload is None:
            return None
        current = str(payload.get("current") or "").strip()
        next_action = str(payload.get("next") or "").strip()
        if not current or not next_action:
            return None
        return {"current": current[:500], "next": next_action[:500]}

    @staticmethod
    def _compact_synthesis_facts(
        report: dict[str, object],
        artifacts: list[dict[str, object]] | None,
    ) -> dict[str, object]:
        """Preserve constituent verdicts before applying the final prompt budget."""
        compact = _parse_report_facts(report)
        constituents: list[dict[str, object]] = []
        entries: list[dict[str, object]] = []
        for artifact in _parse_artifact_rows(artifacts):
            kind = str(artifact.get("artifact_type"))
            if kind in {"snapshot", "stock_snapshot_bundle"}:
                continue
            content = artifact.get("content")
            if kind == "uzi_native_analysis" and isinstance(content, dict):
                # Only the last native analysis supplies the top-level portfolio.
                constituents = [_parse_constituent(row) for row in _parse_artifact_rows(content.get("results"))]
                entries.append(
                    {
                        "artifact_id": artifact.get("artifact_id"),
                        "artifact_type": kind,
                        "content": {
                            "profile": content.get("profile"),
                            "school": content.get("school"),
                            "report_allowed": content.get("report_allowed"),
                            "quality_status": content.get("quality_status"),
                            "critical_count": content.get("critical_count"),
                            "warning_count": content.get("warning_count"),
                            "results": constituents,
                        },
                    }
                )
            else:
                entries.append(
                    {key: value for key, value in artifact.items() if key not in {"source_refs", "raw"}}
                )
        return {
            "portfolio_constituent_results": constituents,
            "report": compact,
            "active_board_artifacts": entries,
        }

    def compose_research_synthesis(
        self,
        *,
        request: str,
        report: dict[str, object],
        artifacts: list[dict[str, object]] | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        max_continuation_attempts: int | None = None,
        raise_on_error: bool = False,
    ) -> dict[str, object] | None:
        """Create a user-facing Chinese synthesis without changing source facts."""
        provider = self.llm_provider
        if not provider_available(provider):
            if raise_on_error:
                raise RuntimeError("research_synthesis_provider_unavailable")
            return None
        complete = _completion_method(provider)
        if complete is None:
            if raise_on_error:
                raise RuntimeError("research_synthesis_provider_missing_complete")
            return None
        facts = json.dumps(
            self._compact_synthesis_facts(report, artifacts),
            ensure_ascii=False,
            default=str,
        )[:48_000]
        completion_kwargs: dict[str, object] = {
            "system_prompt": (
                "你是 Cognitrade Agent OS 的 Main Agent，负责交付研究结果。"
                "请根据提供的结构化证据、方法论输出、风险和数据缺口，独立组织一段中文结论。"
                "不要照抄固定模板，不要补造缺失数据，不要给出买卖指令。"
                "必须保留不确定性、降级项和不构成投资建议的边界。"
                "只返回 JSON："
                "{\"conclusion\":\"中文最终结论\","
                "\"assistant_message\":\"给用户的中文回答\","
                "\"follow_up\":[\"下一步研究动作\"]}。"
            ),
            "user_prompt": f"用户请求：{request}\n结构化研究事实：\n{facts}",
            "temperature": 0.2,
        }
        if timeout_seconds is not None:
            completion_kwargs["timeout_seconds"] = float(timeout_seconds)
        if max_retries is not None:
            completion_kwargs["max_retries"] = int(max_retries)
        if max_continuation_attempts is not None:
            completion_kwargs["max_continuation_attempts"] = int(
                max_continuation_attempts
            )
        if raise_on_error:
            raw = complete(**completion_kwargs)
        else:
            try:
                raw = complete(**completion_kwargs)
            except Exception as exc:  # noqa: BLE001 - Optional synthesis isolates failures from the external provider.
                record_runtime_failure("agent.synthesis", exc)
                return None
        return _parse_synthesis(raw, raise_on_error)

    def _materialize_intake_clarification(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> RequestIntakeDecision:
        """Turn structured Intake gaps into one Main Agent user-facing question."""

        if decision.status != "needs_clarification" or decision.clarification_question:
            return decision
        question = self._generate_intake_clarification(request=request, decision=decision)
        return decision.model_copy(update={"clarification_question": question})

    def _generate_intake_clarification(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> str:
        provider = self.llm_provider
        if provider is not None and provider_available(provider):
            try:
                response = provider.complete(
                    system_prompt=(
                        "You are the single Main Agent of Cognitrade Agent OS. "
                        "Turn the structured request-intake gaps into one concise "
                        "user-facing clarification question. Answer in the user's "
                        "language. Do not guess missing entities, do not perform the "
                        "professional task, and do not mention internal field names "
                        "or implementation details. If the request is ambiguous, "
                        "briefly present the relevant choices. Return only the question."
                    ),
                    user_prompt=json.dumps(
                        {
                            "user_query": request.user_query,
                            "conversation_context": request.conversation_context[-8:],
                            "intent": decision.intent,
                            "domain_id": decision.domain_id,
                            "slots": decision.slots,
                            "constraints": decision.constraints,
                            "missing_fields": decision.missing_fields,
                            "clarification_context": decision.clarification_context,
                        },
                        ensure_ascii=False,
                    ),
                    temperature=0.2,
                ).strip()
                if response:
                    return response
            except Exception as exc:  # noqa: BLE001 - An unavailable provider must not prevent the existing clarification.
                record_runtime_failure("agent.clarification", exc)
        return self._fallback_intake_clarification(request=request, decision=decision)

    @staticmethod
    def _fallback_intake_clarification(
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> str:
        """Generic no-LLM fallback; domain wording remains outside the Pack."""

        labels = {
            "symbols": "标的名称或代码",
            "sector": "板块或行业",
            "review_target_run_id": "需要复核的历史运行",
            "intent_or_target": "任务目标或研究对象",
        }
        missing = [labels.get(field, field) for field in decision.missing_fields]
        requested = "、".join(dict.fromkeys(missing)) or "必要信息"
        scope = str(decision.slots.get("sector") or "").strip()
        if scope and "symbols" in decision.missing_fields:
            requested = f"具体的{scope}标的名称或代码"
        if any("\u4e00" <= char <= "\u9fff" for char in request.user_query):
            return f"为了继续处理，请补充{requested}。"
        return f"To continue, please provide: {requested}."

    def _control_result(
        self,
        *,
        root: Path,
        state: MainAgentState,
        status: RunStatus,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        tool_results: list[CoreToolResult],
        event_callback: _EventCallback | None,
    ) -> MainAgentRunResult:
        state = state.model_copy(
            update={
                "status": status,
                "tool_call_ids": [item.call_id for item in tool_results],
                "updated_at": utc_now(),
            }
        )
        self._persist_state(root, state)
        self._emit(
            root,
            event_callback,
            f"main_agent_{status}",
            run_id=state.run_id,
            thread_id=state.thread_id,
            request_id=state.request_id,
            mode=state.mode,
        )
        return MainAgentRunResult(
            run_id=state.run_id,
            thread_id=state.thread_id,
            request_id=state.request_id,
            status=status,
            mode=state.mode,
            intent=decision.intent,
            message=(
                "Agent OS Core Agent Loop 已暂停。"
                if status == "paused"
                else "Agent OS Core Agent Loop 已取消。"
            ),
            artifact_ids=list(state.artifact_ids),
            tool_calls=tool_results,
            state=state,
        )

    def _tool_loop_limit(self) -> int:
        # Minimal external hosts can omit the tool-loop configuration.
        settings = self.settings
        limit = settings.max_agent_tool_loop_turns if isinstance(settings, Settings) else getattr(
            settings, "max_agent_tool_loop_turns", 4
        )
        return max(1, min(int(limit), 32))

    def _apply_stop_hook_candidate(
        self,
        *,
        message: str | None,
        state: MainAgentState,
        root: Path,
        hook_runtime: HookRuntime | None,
        follow_up_runtime: FollowUpRuntime | None,
        turn_config: TurnConfig | None,
        event_callback: _EventCallback | None,
        stop_target: Literal["stop", "subagent_stop"] = "stop",
        parent_turn_id: str | None = None,
        agent_id: str | None = None,
        agent_type: str | None = None,
        agent_transcript_ref: str | None = None,
    ) -> tuple[MainAgentState, bool]:
        """Run the execution-time stop decision for a Root or Child Turn."""
        if (
            hook_runtime is None
            or turn_config is None
            or turn_config.hook_config is None
            or not turn_config.hook_config.enabled
        ):
            return state, False
        hook_input = StopHookInput(
            session_id=state.thread_id,
            run_id=state.run_id,
            thread_id=state.thread_id,
            turn_id=self._event_turn_ids.get(state.run_id, state.run_id),
            task_type=turn_config.task_type,
            target=stop_target,
            cwd=str(root),
            transcript_ref=str(root / "task_state.json"),
            parent_turn_id=parent_turn_id,
            agent_id=agent_id,
            agent_type=agent_type,
            agent_transcript_ref=agent_transcript_ref,
            stop_hook_active=state.stop_hook_active,
            last_assistant_message=message,
            hook_iteration=state.hook_iteration,
        )
        decision: StopHookOutcome = hook_runtime.run_stop(
            hook_input,
            policy=turn_config.hook_config.policy,
        )
        if not decision.should_block:
            return state.model_copy(update={"stop_hook_active": False}), False

        blocked = _BlockedTurn(self, state, message, root, event_callback)
        return blocked.record(
            decision,
            turn_config.hook_config.policy.max_stop_continuations,
            follow_up_runtime,
        )

    @staticmethod
    def _provider_tool_turn(
        *,
        provider: object,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        transcript: list[dict[str, object]],
        native_turn: Callable[..., object],
        definitions: Iterable[ToolDefinition],
    ) -> AgentTurnResponse:
        del decision
        schemas = [
            {
                "name": item.name,
                "description": item.description,
                "input_schema": item.input_schema or {"type": "object"},
            }
            for item in definitions
        ]
        try:
            raw = native_turn(
                system_prompt=(
                    "You are the single Main Agent of Cognitrade Agent OS. "
                    "Use only the supplied tools. Return a final user-facing answer "
                    "when no more tool calls are needed. Do not invent professional facts. "
                    "When useful, include one public progress block in the exact form "
                    '<progress>{"current":"...","next":"..."}</progress>. '
                    "Keep it short, describe only the public operational status, and never "
                    "include hidden reasoning or private chain-of-thought."
                ),
                user_prompt=request.user_query,
                messages=list(transcript),
                tools=schemas,
                temperature=0.2,
            )
        except TypeError:
            # Existing providers with the shorter call signature omit the messages argument.
            raw = native_turn(
                system_prompt=(
                    "You are the single Main Agent of Cognitrade Agent OS. "
                    "Use only the supplied tools and answer the user directly. "
                    "When useful, include one public progress block in the exact form "
                    '<progress>{"current":"...","next":"..."}</progress>. '
                    "Keep it short and operational; never include hidden reasoning."
                ),
                user_prompt=request.user_query,
                tools=schemas,
                temperature=0.2,
            )
        if isinstance(raw, AgentTurnResponse):
            return raw
        if isinstance(raw, str):
            return AgentTurnResponse(message=raw)
        return AgentTurnResponse.model_validate(raw)

    @staticmethod
    def _response_progress(
        response: AgentTurnResponse,
        *,
        fallback_current: str,
        fallback_next: str,
    ) -> tuple[str, str]:
        progress = response.public_progress
        current = str(progress.current if progress else "").strip() or fallback_current
        next_action = str(progress.next if progress else "").strip() or fallback_next
        return current[:500], next_action[:500]

    @staticmethod
    def _trim_tool_output(output: dict[str, object]) -> dict[str, object]:
        encoded = repr(output)
        if len(encoded) <= 20_000:
            return dict(output)
        return {"summary": encoded[:20_000], "truncated": True}

    @staticmethod
    def _tool_output_summary(result: CoreToolResult) -> str:
        if result.status != "completed":
            return str(result.error or result.status)
        output = result.output
        for key in ("message", "summary", "content", "result"):
            value = output.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:2_000]
        try:
            encoded = json.dumps(output, ensure_ascii=False, default=str)
        except TypeError:
            # A non-JSON key in a tool payload still has a printable representation.
            encoded = repr(output)
        return encoded[:2_000]

    @staticmethod
    def _trim_transcript(transcript: list[dict[str, object]]) -> list[dict[str, object]]:
        rows = transcript[-100:]
        return [dict(row) for row in rows]

    def _emit_loop_progress(
        self,
        root: Path,
        callback: _EventCallback | None,
        *,
        state: MainAgentState,
        turn: int,
        phase: str,
        current_action: str,
        next_action: str,
        status: str = "running",
    ) -> None:
        """Persist factual loop state without exposing hidden reasoning."""
        current = str(current_action).strip()
        next_step = str(next_action).strip()
        self._emit(
            root,
            callback,
            "agent_progress",
            run_id=state.run_id,
            thread_id=state.thread_id,
            request_id=state.request_id,
            actor="main_agent",
            progress_kind="main_agent_loop",
            phase=phase,
            turn=turn,
            status=status,
            current_action=current,
            next_action=next_step,
            message=f"当前：{current}；下一步：{next_step}",
        )

    @staticmethod
    def _has_deterministic_core_route(query: str) -> bool:
        normalized = re.sub(r"\s+", " ", str(query or "")).lower()
        return any(
            marker in normalized or marker in query
            for marker in (
                "who are you",
                "你是谁",
                "what can you do",
                "你能做什么",
                "怎么用",
                "read file",
                "读取文件",
                "search files",
                "搜索文件",
                "invoke skill",
                "调用 skill",
                "调用技能",
                "run status",
                "运行状态",
                "任务状态",
            )
        )

    def _answer(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        context: CoreToolContext,
        tool_results: list[CoreToolResult],
    ) -> str:
        query = request.user_query.strip()
        normalized = re.sub(r"\s+", " ", query).lower()
        if any(marker in normalized or marker in query for marker in ("who are you", "你是谁")):
            return (
                "我是 Cognitrade Agent OS 的 Main Agent。"
                "我可以直接处理基础对话和 Core Tool；当任务需要专业 DomainPack、多个 Subagent、"
                "并发或质量 Gate 时，会按需进入动态 ExecutionGraph。"
            )
        if any(
            marker in normalized or marker in query
            for marker in ("what can you do", "你能做什么", "怎么用", "how do i use")
        ):
            return (
                "我可以进行普通对话、读取和检查受权限控制的运行数据、调用 Core Tool，"
                "并在需要时调度 DomainPack Subagent 组成动态研究图。"
            )
        tool_answer = _answer_with_tools(self.tools, query, normalized, context, tool_results)
        if tool_answer is not None:
            return tool_answer
        if self._is_context_recall(query):
            context_answer = self._context_recall_answer(request)
            if context_answer:
                return context_answer
        if self.llm_provider is not None and provider_available(self.llm_provider):
            prompt = self._prompt(request=request, decision=decision)
            try:
                return self.llm_provider.complete(
                    system_prompt=(
                        "You are the single Main Agent of Cognitrade Agent OS. "
                        "Answer the user directly in the user's language. "
                        "Do not claim professional domain conclusions without a DomainPack run."
                    ),
                    user_prompt=prompt,
                    temperature=0.2,
                ).strip()
            except Exception as exc:  # noqa: BLE001 - Keep the existing user-visible response to provider failure.
                record_runtime_failure("agent.answer", exc)
        return (
            "Agent OS Core 已接收这个请求，但当前没有可用的 LLM Provider 或匹配的专业 DomainPack。"
            "你可以继续提供更具体的任务，或安装对应的 DomainPack。"
        )

    @staticmethod
    def _is_context_recall(query: str) -> bool:
        normalized = re.sub(r"\s+", " ", query).casefold()
        chinese_markers = (
            "".join(map(chr, (0x521a, 0x521a, 0x5728, 0x7814, 0x7a76, 0x4ec0, 0x4e48))),
            "".join(map(chr, (0x521a, 0x624d, 0x5728, 0x7814, 0x7a76, 0x4ec0, 0x4e48))),
            "".join(map(chr, (0x521a, 0x521a, 0x5206, 0x6790, 0x4e86, 0x4ec0, 0x4e48))),
            "".join(map(chr, (0x521a, 0x624d, 0x5206, 0x6790, 0x4e86, 0x4ec0, 0x4e48))),
        )
        if any(marker in query for marker in chinese_markers):
            return True
        return any(
            marker in normalized or marker in query
            for marker in (
                "what were we researching",
                "what did we just research",
                "what were we analyzing",
                "what did we just analyze",
                "\\u521a\\u521a\\u5728\\u7814\\u7a76\\u4ec0\\u4e48",
                "\\u521a\\u624d\\u5728\\u7814\\u7a76\\u4ec0\\u4e48",
                "\\u521a\\u521a\\u5206\\u6790\\u4e86\\u4ec0\\u4e48",
                "\\u521a\\u624d\\u5206\\u6790\\u4e86\\u4ec0\\u4e48",
            )
        )

    @staticmethod
    def _context_recall_answer(request: RequestEnvelope) -> str | None:
        subject = ""
        summary = ""
        for item in reversed(request.conversation_context):
            content = str(item.get("content") or item.get("summary") or "").strip()
            if not content:
                continue
            role = str(item.get("role") or "").strip()
            turn_type = str(item.get("turn_type") or "").strip()
            if not subject and role == "user" and turn_type == "research_query":
                subject = content
            if not summary and role == "assistant" and turn_type == "research_result":
                summary = content
        if not subject and not summary:
            return None
        prefix = "".join(map(chr, (0x521a, 0x521a, 0x4e3b, 0x8981, 0x7814, 0x7a76, 0x7684, 0x662f)))
        if subject and summary:
            return f"{prefix}: {subject} | Previous result summary: {summary[:600]}"
        return f"{prefix}: {subject or summary}"

    @staticmethod
    def _prompt(*, request: RequestEnvelope, decision: RequestIntakeDecision) -> str:
        return "\n".join(
            [
                f"Request kind: {decision.request_kind}",
                f"Candidate capabilities: {', '.join(decision.candidate_capabilities)}",
                f"User request: {request.user_query}",
                f"Conversation context: {request.conversation_context}",
            ]
        )

    @staticmethod
    def _assistant_artifact(
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        run_id: str,
        thread_id: str,
        message: str | None,
        tool_results: list[CoreToolResult],
    ) -> ArtifactRecord:
        return ArtifactRecord(
            artifact_type="assistant_message",
            schema_version="1",
            run_id=run_id,
            thread_id=thread_id,
            request_id=request.request_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            producer=ArtifactProducer(
                executor="main_agent",
                capability="core.conversation.answer",
                node_id=None,
                subagent_type=None,
                domain_id=None,
                responsibility_node_id="main_agent",
            ),
            content={
                "message": message,
                "request_kind": decision.request_kind,
                "intent": decision.intent,
                "tool_call_ids": [item.call_id for item in tool_results],
            },
            source_refs=[{"type": "request", "id": request.request_id}],
            confidence=decision.confidence or 0.5,
        )

    @staticmethod
    def _persist_state(root: Path, state: MainAgentState) -> None:
        write_json(root / "main_agent_state.json", state.model_dump(mode="json"))

    def _emit(
        self,
        root: Path,
        callback: _EventCallback | None,
        event_type: str,
        **payload: Any,
    ) -> None:
        event_payload = dict(payload)
        saved = read_json(root / "request.json")
        request_payload = saved if isinstance(saved, dict) else {}
        event_payload.setdefault("run_id", "unknown")
        event_payload.setdefault("thread_id", "unknown")
        event_payload.setdefault("request_id", "unknown")
        event_payload.setdefault(
            "user_id",
            request_payload.get("user_id"),
        )
        event_payload.setdefault(
            "tenant_id",
            request_payload.get("tenant_id"),
        )
        event_payload.setdefault("graph_revision", None)
        event_payload.setdefault("actor", "main_agent")
        run_id = str(event_payload["run_id"])
        with self._event_lock:
            event = EventEnvelope(
                event_type=event_type,
                turn_id=self._event_turn_ids.get(run_id),
                sequence=0,
                **event_payload,
            ).model_dump(mode="json")
            event = append_canonical_event(root / "execution_events.jsonl", event)
        if callback is not None:
            callback(event)


__all__ = ["MainAgent", "MainAgentPlanRole"]
