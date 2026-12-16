from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from research_system.configuration import Settings
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.presentation.display import runtime_status_message
from research_system.runtime.storage.jsonl import read_json
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.execution_runtime import ExecutionRunResult

if TYPE_CHECKING:
    from research_system.runtime.agent_os import AgentOS
    from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner

_SYNTHESIS_FINALIZATION_RESERVE_SECONDS = 2.0
_MIN_SYNTHESIS_BUDGET_SECONDS = 1.0


def ensure_graph_assistant_message(
    agent_os: AgentOS,
    result: ExecutionRunResult,
    *,
    deadline_at: float | None = None,
) -> ExecutionRunResult:
    runner = agent_os._runner(result.snapshot.run_id)
    artifacts = runner.board.list_artifacts(run_id=result.snapshot.run_id, status="active")
    reports = [artifact for artifact in artifacts if artifact.artifact_type == "research_report"]
    report = reports[-1] if reports else None
    delivery_artifacts = [
        artifact
        for artifact in artifacts
        if artifact.artifact_type not in {"assistant_message", "main_agent_synthesis"}
    ]
    existing_syntheses = runner.board.list_artifacts(
        run_id=result.snapshot.run_id,
        artifact_type="main_agent_synthesis",
        status="active",
    )
    latest_existing_synthesis = existing_syntheses[-1] if existing_syntheses else None
    synthesis_artifact, synthesis = _select_synthesis(existing_syntheses, report, delivery_artifacts)
    existing = runner.board.list_artifacts(
        run_id=result.snapshot.run_id,
        artifact_type="assistant_message",
        status="active",
    )
    delivery = _GraphDelivery(
        agent_os,
        runner,
        result,
        report,
        delivery_artifacts,
        latest_existing_synthesis,
        synthesis_artifact,
        synthesis,
    )
    assistant = existing[-1] if existing else None
    if assistant is not None:
        previous = delivery.reuse_assistant(assistant)
        if previous is not None:
            return previous

    if result.snapshot.status not in {"completed", "completed_partial"}:
        # Supersede the previous success on a failed or interrupted rerun.
        delivery.synthesis_artifact = None
        delivery.synthesis = None
    elif result.snapshot.graph.domain_id == "finance_ashare" and delivery_artifacts:
        delivery.prepare_synthesis(deadline_at)
    return delivery.publish(assistant)


def _select_synthesis(
    existing: list[ArtifactRecord], report: ArtifactRecord | None, artifacts: list[ArtifactRecord]
) -> tuple[ArtifactRecord | None, dict[str, object] | None]:
    for candidate in reversed(existing):
        if _synthesis_matches_delivery(candidate, report=report, delivery_artifacts=artifacts):
            payload = _synthesis_payload(candidate.content)
            if payload is not None:
                return candidate, payload
    return None, None


def _parse_source_ids(content: dict[str, object]) -> set[str]:
    ids = cast(Iterable[object], content.get("source_artifact_ids") or [])
    return {str(item) for item in ids if str(item).strip()}


@dataclass(frozen=True)
class _SynthesisRequest:
    text: str
    intent: str
    holding_report_child: bool

    @classmethod
    def from_request(
        cls, runner: ExecutionGraphRunner, result: ExecutionRunResult
    ) -> _SynthesisRequest:
        # Only the nested constraints have an optional shape in older request files.
        request_payload = cast(dict[str, object], read_json(runner.run_root / "request.json") or {})
        constraints = request_payload.get("constraints")
        request_text = str(
            request_payload.get("user_query")
            or request_payload.get("query")
            or result.snapshot.graph.objective
            or ""
        )
        request_intent = str(
            request_payload.get("intent") or result.snapshot.graph.metadata.get("intent") or ""
        ).strip()
        return cls(
            request_text,
            request_intent,
            isinstance(constraints, dict) and constraints.get("fund_holding_report_child") is True,
        )


@dataclass
class _GraphDelivery:
    agent_os: AgentOS
    runner: ExecutionGraphRunner
    result: ExecutionRunResult
    report: ArtifactRecord | None
    delivery_artifacts: list[ArtifactRecord]
    latest_existing_synthesis: ArtifactRecord | None
    synthesis_artifact: ArtifactRecord | None
    synthesis: dict[str, object] | None
    synthesis_unavailable: bool = field(init=False, default=False)
    synthesis_artifact_pending: bool = field(init=False, default=False)
    synthesis_model_generated: bool = field(init=False, default=True)
    synthesis_fallback_reason: str | None = field(init=False, default=None)

    def reuse_assistant(self, assistant: ArtifactRecord) -> ExecutionRunResult | None:
        result, runner = self.result, self.runner
        assistant_id = assistant.artifact_id
        existing_content = assistant.content
        existing_delivery_status = str(
            existing_content.get("delivery_status") or result.snapshot.status
        )
        source_ids = _parse_source_ids(existing_content)
        canonical = (
            self.synthesis_artifact is not None
            and self.synthesis_artifact.artifact_id in source_ids
            and existing_delivery_status == "completed"
        )
        if result.snapshot.status not in {"completed", "completed_partial"}:
            return None
        if result.snapshot.graph.domain_id == "finance_ashare" and not canonical:
            # A pack reply or a crash between writes still needs a linked assistant.
            if self.delivery_artifacts or self.synthesis_artifact is not None:
                return None
            if (
                result.snapshot.status == "completed"
                or existing_delivery_status != "synthesis_unavailable"
            ):
                return self.mark_partial(assistant)
        elif result.snapshot.status == "completed_partial" and canonical and self.delivery_artifacts:
            self.agent_os._mark_graph_completed_delivery(result=result, runner=runner)
        existing_event_type = (
            "assistant_message_ready"
            if existing_delivery_status == "completed"
            else "assistant_message_status"
        )
        runner._emit(
            existing_event_type,
            run_id=result.snapshot.run_id,
            thread_id=result.snapshot.thread_id,
            request_id=result.snapshot.request_id,
            mode="graph",
            delivery_status=existing_delivery_status,
            message=str(existing_content.get("message") or ""),
            artifact_ids=[assistant_id],
        )
        return result.model_copy(
            update={
                "artifact_ids": [*result.artifact_ids, assistant_id]
                if assistant_id not in result.artifact_ids
                else result.artifact_ids,
            }
        )

    def mark_partial(self, assistant: ArtifactRecord) -> ExecutionRunResult:
        result, runner = self.result, self.runner
        existing_content = assistant.content
        self.agent_os._mark_graph_partial_delivery(result=result, runner=runner)
        partial_artifact = runner.board.add(
            assistant.model_copy(
                update={
                    "artifact_id": generate_ulid(),
                    "artifact_version": assistant.artifact_version + 1,
                    "supersedes_artifact_id": assistant.artifact_id,
                    "content": {
                        **existing_content,
                        "delivery_status": "synthesis_unavailable",
                        "synthesis_unavailable": True,
                    },
                }
            )
        )
        runner._emit(
            "assistant_message_status",
            run_id=result.snapshot.run_id,
            thread_id=result.snapshot.thread_id,
            request_id=result.snapshot.request_id,
            mode="graph",
            delivery_status="synthesis_unavailable",
            synthesis_unavailable=True,
            message=str(existing_content.get("message") or ""),
            artifact_ids=[partial_artifact.artifact_id],
        )
        return result.model_copy(
            update={
                "artifact_ids": [
                    *result.artifact_ids,
                    partial_artifact.artifact_id,
                ],
            }
        )

    def prepare_synthesis(self, deadline_at: float | None) -> None:
        request = _SynthesisRequest.from_request(self.runner, self.result)
        board_facts = [artifact.model_dump(mode="json") for artifact in self.delivery_artifacts]
        if self.synthesis_artifact is not None:
            return
        report = self.report
        if request.holding_report_child and report is not None:
            # Holding-report children are hidden orchestration Runs. Their
            # quality-gated report is already the canonical deliverable.
            report_content = dict(report.content)
            conclusion = str(
                report_content.get("conclusion")
                or report_content.get("summary")
                or "UZI 股票研究报告已完成并通过质量门。"
            ).strip()
            self.synthesis = {
                "conclusion": conclusion[:2_000],
                "assistant_message": "持仓股票的 UZI 研究报告已生成并通过质量门，可在基金研究页查看或导出。",
                "follow_up": [],
            }
            self.synthesis_model_generated = False
            self.synthesis_fallback_reason = "fund_holding_report_is_canonical"
        elif request.intent == "fund_research" and report is not None:
            # Fund reports already contain the governed conclusion, risks
            # and follow-up actions; a second model call adds no evidence.
            self.synthesis = _deterministic_report_synthesis(report.content)
            self.synthesis_model_generated = False
            self.synthesis_fallback_reason = "fund_report_is_canonical"
        else:
            self.compose_synthesis(request.text, board_facts, deadline_at)
        if self.synthesis:
            self.synthesis_artifact = self.build_synthesis(self.synthesis)
            self.synthesis_artifact_pending = True
        else:
            self.synthesis_unavailable = True
            self.agent_os._mark_graph_partial_delivery(result=self.result, runner=self.runner)
            self.result = self.result.model_copy(
                update={"snapshot": self.result.snapshot.model_copy(deep=True)}
            )

    def compose_synthesis(
        self,
        request_text: str,
        board_facts: list[dict[str, object]],
        deadline_at: float | None,
    ) -> None:
        report, runner, agent_os = self.report, self.runner, self.agent_os
        synthesis_budget = _synthesis_budget_seconds(
            agent_os,
            deadline_at=deadline_at,
        )
        if synthesis_budget is None:
            self.synthesis_fallback_reason = "turn_deadline_budget_exhausted"
        else:
            runner._emit(
                "main_agent_synthesis_started",
                timeout_seconds=synthesis_budget,
                max_retries=0,
                max_continuation_attempts=0,
            )
            try:
                self.synthesis = agent_os.main_agent.compose_research_synthesis(
                    request=request_text,
                    report=dict(report.content)
                    if report is not None
                    else {
                        "delivery_mode": "method_specific",
                        "artifact_types": [
                            artifact.artifact_type for artifact in self.delivery_artifacts
                        ],
                    },
                    artifacts=board_facts,
                    timeout_seconds=synthesis_budget,
                    max_retries=0,
                    max_continuation_attempts=0,
                    raise_on_error=True,
                )
            except Exception as exc:  # noqa: BLE001 - An optional model call cannot erase a completed report.
                record_runtime_failure("graph.synthesis", exc)
                self.synthesis_fallback_reason = f"model_error:{exc.__class__.__name__}"
                runner._emit(
                    "main_agent_synthesis_failed",
                    error_type=exc.__class__.__name__,
                    error=str(exc)[:1_000],
                    fallback_available=report is not None,
                )
            else:
                if self.synthesis is None:
                    self.synthesis_fallback_reason = "model_returned_no_synthesis"
        if self.synthesis is None and report is not None:
            self.synthesis = _deterministic_report_synthesis(report.content)
            self.synthesis_model_generated = False

    def source_refs(self) -> list[dict[str, object]]:
        source_refs: list[dict[str, object]] = []
        for artifact in self.delivery_artifacts:
            for source_ref in artifact.source_refs:
                if source_ref not in source_refs:
                    source_refs.append(source_ref)
        return source_refs

    def build_synthesis(self, synthesis: dict[str, object]) -> ArtifactRecord:
        report, result, delivery_artifacts = self.report, self.result, self.delivery_artifacts
        latest_existing_synthesis = self.latest_existing_synthesis
        return ArtifactRecord(
            artifact_id=generate_ulid(),
            artifact_type="main_agent_synthesis",
            schema_version="1",
            artifact_version=(
                latest_existing_synthesis.artifact_version + 1
                if latest_existing_synthesis is not None
                else 1
            ),
            supersedes_artifact_id=(
                latest_existing_synthesis.artifact_id if latest_existing_synthesis is not None else None
            ),
            run_id=result.snapshot.run_id,
            thread_id=result.snapshot.thread_id,
            request_id=result.snapshot.request_id,
            user_id=result.snapshot.user_id,
            tenant_id=result.snapshot.tenant_id,
            producer=ArtifactProducer(
                executor="main_agent",
                capability="core.research.synthesize",
                domain_id=result.snapshot.graph.domain_id,
                responsibility_node_id="main_agent",
            ),
            content={
                **synthesis,
                "source_artifact_id": (
                    report.artifact_id if report is not None else delivery_artifacts[0].artifact_id
                ),
                "source_artifact_ids": [artifact.artifact_id for artifact in delivery_artifacts],
                "model_generated": self.synthesis_model_generated,
                **(
                    {"fallback_reason": self.synthesis_fallback_reason}
                    if self.synthesis_fallback_reason
                    else {}
                ),
            },
            source_refs=self.source_refs(),
            parent_artifact_ids=[artifact.artifact_id for artifact in delivery_artifacts],
            confidence=min(float(artifact.confidence or 0.0) for artifact in delivery_artifacts),
            risk_flags=[
                *dict.fromkeys(flag for artifact in delivery_artifacts for flag in artifact.risk_flags),
                "main_agent_synthesis",
                *(["deterministic_delivery_fallback"] if not self.synthesis_model_generated else []),
            ],
        )

    def message_and_sources(
        self, delivery_completed: bool, synthesis_unavailable: bool
    ) -> tuple[str, list[dict[str, object]]]:
        report, result, synthesis = self.report, self.result, self.synthesis
        content = report.content if report is not None else {}
        if synthesis_unavailable:
            message = "专业研究产物已完成，但主 Agent 暂时无法生成最终答复，请稍后重试。"
            source_refs = list(report.source_refs) if report is not None else []
        elif delivery_completed:
            if synthesis:
                message = str(synthesis.get("assistant_message") or "主 Agent 已完成研究交付。")
            else:
                message = str(
                    content.get("conclusion") or content.get("summary") or "Agent OS 图运行已完成。"
                )
            source_refs = list(report.source_refs) if report is not None else []
            if not source_refs:
                source_refs = self.source_refs()
            if not source_refs:
                source_refs = [{"type": "request", "id": result.snapshot.request_id}]
        elif result.snapshot.clarification_question:
            message = result.snapshot.clarification_question
            source_refs = [{"type": "request", "id": result.snapshot.request_id}]
        else:
            message = {
                "gated": "Agent OS 已生成专业产物，但交付被质量门禁或审批阻止。",
                "waiting_approval": "Agent OS 正在等待所需审批，审批通过后才能交付。",
                "failed": "Agent OS 未能完成专业运行，已生成的产物仍可查看。",
            }.get(
                result.snapshot.status,
                runtime_status_message(result.snapshot.status, subject="Agent OS 图运行"),
            )
            source_refs = [{"type": "request", "id": result.snapshot.request_id}]
        return message, source_refs

    def build_assistant(
        self,
        existing_assistant: ArtifactRecord | None,
        message: str,
        source_refs: list[dict[str, object]],
        delivery_status: str,
        delivery_completed: bool,
        synthesis_unavailable: bool,
    ) -> ArtifactRecord:
        report, result, delivery_artifacts = self.report, self.result, self.delivery_artifacts
        synthesis_artifact = self.synthesis_artifact
        parent_ids = [
            artifact_id
            for artifact_id in (
                report.artifact_id if report is not None else None,
                synthesis_artifact.artifact_id if synthesis_artifact is not None else None,
                *(artifact.artifact_id for artifact in delivery_artifacts if report is None),
            )
            if artifact_id
        ]
        return ArtifactRecord(
            artifact_id=generate_ulid(),
            artifact_type="assistant_message",
            schema_version="1",
            artifact_version=(
                existing_assistant.artifact_version + 1 if existing_assistant is not None else 1
            ),
            supersedes_artifact_id=(
                existing_assistant.artifact_id if existing_assistant is not None else None
            ),
            run_id=result.snapshot.run_id,
            thread_id=result.snapshot.thread_id,
            request_id=result.snapshot.request_id,
            user_id=result.snapshot.user_id,
            tenant_id=result.snapshot.tenant_id,
            producer=ArtifactProducer(
                executor="main_agent",
                capability="core.message.compose",
                domain_id=result.snapshot.graph.domain_id,
                responsibility_node_id="main_agent",
            ),
            content={
                "message": message,
                "source_artifact_ids": parent_ids,
                "mode": "graph",
                "delivery_status": delivery_status,
                "synthesis_unavailable": synthesis_unavailable,
            },
            source_refs=source_refs,
            parent_artifact_ids=parent_ids,
            confidence=(
                report.confidence
                if delivery_completed and report is not None and not synthesis_unavailable
                else (
                    min(
                        (float(artifact.confidence or 0.0) for artifact in delivery_artifacts),
                        default=0.0,
                    )
                    if delivery_completed and not synthesis_unavailable
                    else 0.0
                )
            ),
        )

    def store_assistant(self, assistant_record: ArtifactRecord) -> ArtifactRecord:
        runner, report = self.runner, self.report
        synthesis_artifact = self.synthesis_artifact
        if self.synthesis_artifact_pending and synthesis_artifact is not None:
            self.synthesis_artifact, assistant = runner.board.add_many(
                [synthesis_artifact, assistant_record]
            )
            if self.synthesis_model_generated:
                runner._emit(
                    "main_agent_synthesis_completed",
                    model_generated=True,
                    artifact_ids=[self.synthesis_artifact.artifact_id],
                )
            else:
                runner._emit(
                    "main_agent_synthesis_fallback",
                    reason=self.synthesis_fallback_reason or "report_backed_fallback",
                    source_artifact_id=(report.artifact_id if report is not None else None),
                    artifact_ids=[self.synthesis_artifact.artifact_id],
                )
        else:
            assistant = runner.board.add(assistant_record)
        return assistant

    def publish(self, existing_assistant: ArtifactRecord | None) -> ExecutionRunResult:
        result, runner, report = self.result, self.runner, self.report
        synthesis_unavailable = self.synthesis_unavailable or (
            result.snapshot.status == "completed_partial" and self.synthesis_artifact is None
        )
        delivery_recovered = bool(
            result.snapshot.status == "completed_partial"
            and self.synthesis is not None
            and self.delivery_artifacts
            and not synthesis_unavailable
        )
        delivery_completed = result.snapshot.status == "completed" or delivery_recovered
        message, source_refs = self.message_and_sources(delivery_completed, synthesis_unavailable)
        delivery_status = (
            "synthesis_unavailable"
            if synthesis_unavailable
            else ("completed" if delivery_completed else result.snapshot.status)
        )
        assistant_event_type = (
            "assistant_message_ready" if delivery_status == "completed" else "assistant_message_status"
        )
        assistant = self.store_assistant(
            self.build_assistant(
                existing_assistant,
                message,
                source_refs,
                delivery_status,
                delivery_completed,
                synthesis_unavailable,
            )
        )
        synthesis_artifact = self.synthesis_artifact
        if delivery_recovered:
            self.agent_os._mark_graph_completed_delivery(result=result, runner=runner)
        runner._emit(
            assistant_event_type,
            run_id=result.snapshot.run_id,
            thread_id=result.snapshot.thread_id,
            request_id=result.snapshot.request_id,
            mode="graph",
            delivery_status=delivery_status,
            message=message,
            artifact_ids=[assistant.artifact_id],
            source_artifact_ids=[
                artifact_id
                for artifact_id in (
                    report.artifact_id if report is not None else None,
                    synthesis_artifact.artifact_id if synthesis_artifact is not None else None,
                )
                if artifact_id
            ],
        )
        return result.model_copy(
            update={
                "artifact_ids": list(
                    dict.fromkeys(
                        [
                            *result.artifact_ids,
                            *(
                                [synthesis_artifact.artifact_id]
                                if synthesis_artifact is not None
                                else []
                            ),
                            assistant.artifact_id,
                        ]
                    )
                ),
            }
        )


def _synthesis_matches_delivery(
    synthesis_artifact: ArtifactRecord,
    *,
    report: ArtifactRecord | None,
    delivery_artifacts: list[ArtifactRecord],
) -> bool:
    content = synthesis_artifact.content
    source_ids = _parse_source_ids(content)
    source_id = str(content.get("source_artifact_id") or "").strip()
    if report is not None:
        return report.artifact_id == source_id or report.artifact_id in source_ids
    active_delivery_ids = {artifact.artifact_id for artifact in delivery_artifacts}
    return bool(source_ids) and source_ids == active_delivery_ids


def _synthesis_budget_seconds(
    agent_os: AgentOS,
    *,
    deadline_at: float | None,
) -> float | None:
    settings = agent_os.settings
    # Embedded agents can omit the synthesis timeout.
    configured = float(
        settings.llm_request_timeout_seconds
        if type(settings) is Settings
        else getattr(settings, "llm_request_timeout_seconds", 25.0)
    )
    if deadline_at is None:
        return configured
    available = float(deadline_at) - monotonic() - _SYNTHESIS_FINALIZATION_RESERVE_SECONDS
    if available < _MIN_SYNTHESIS_BUDGET_SECONDS:
        return None
    return min(configured, available)


def _deterministic_report_synthesis(
    report_content: dict[str, object],
) -> dict[str, object] | None:
    conclusion = str(report_content.get("conclusion") or report_content.get("summary") or "").strip()
    if not conclusion:
        return None
    risk_items = _report_text_items(report_content.get("risk"), limit=3)
    assistant_message = conclusion
    if risk_items:
        assistant_message = f"{conclusion}\n\n主要风险与限制：{'；'.join(risk_items)}"
    follow_up = _report_text_items(
        report_content.get("follow_up"),
        limit=5,
        max_length=500,
    )
    return {
        "conclusion": conclusion[:2_000],
        "assistant_message": assistant_message[:4_000],
        "follow_up": follow_up,
    }


def _synthesis_payload(content: dict[str, object]) -> dict[str, object] | None:
    conclusion = str(content.get("conclusion") or "").strip()
    assistant_message = str(content.get("assistant_message") or conclusion).strip()
    if not conclusion or not assistant_message:
        return None
    return {
        "conclusion": conclusion[:2_000],
        "assistant_message": assistant_message[:4_000],
        "follow_up": _report_text_items(
            content.get("follow_up"),
            limit=5,
            max_length=500,
        ),
    }


def _report_text_items(
    value: Any,
    *,
    limit: int,
    max_length: int | None = None,
) -> list[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = list(value)
    else:
        values = []
    items = [str(item).strip() for item in values if str(item).strip()]
    if max_length is not None:
        items = [item[:max_length] for item in items]
    return items[:limit]


__all__ = ["ensure_graph_assistant_message"]
