"""Request projection for planning, frozen graph seeds and non-graph turns."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from research_system.common.records import parse_required_record
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.runtime.storage.runs.run_store import (
    compact_persisted_request,
)
from research_system.schemas.artifacts import ArtifactDraft
from research_system.schemas.core_runtime import (
    RequestIntakeDecision,
)
from research_system.schemas.domain_pack import (
    CapabilityPlanningRequest,
    DomainPackManifest,
)
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.protocol import (
    RequestEnvelope,
)

EventCallback = Callable[[dict[str, Any]], None]


def parse_run_document(value: object, name: str, run_id: str) -> dict[str, object]:
    """Preserve the public missing-document error for legacy or incomplete runs."""
    return parse_required_record(value, lambda: ValueError(f"{name} is missing: {run_id}"))


def read_run_fields(path: Path) -> dict[str, object]:
    """An absent legacy state file carries no fields. Nonempty malformed records still fail at use."""
    fields = read_json(path)
    return cast(dict[str, object], fields) if fields else {}


_ARTIFACT_BACKED_INTENT_INPUT_KEYS = frozenset(
    {
        "market_data_bundle",
        "report_data_manifest",
        "snapshots",
        "source_refs",
        "user_request",
    }
)


def parse_graph_input(request: RequestEnvelope) -> dict[str, object]:
    input_payload = dict(request.slots.get("user_request") or {})
    if (
        str(request.constraints.get("data_source_mode") or "").strip().lower()
        == "bundle_only"
    ):
        # Formal preflight has already replaced these top-level slots
        # with trusted frozen inputs. A nested request may predate that
        # binding; it cannot shadow it or restore an unpinned workflow.
        for key in (
            "snapshots",
            "source_refs",
            "market_data_bundle",
            "report_data_manifest",
        ):
            if key in request.slots:
                input_payload[key] = request.slots[key]
            elif key in input_payload:
                raise ValueError(
                    f"bundle_only nested {key} has no trusted top-level binding"
                )
        # Avoid duplicating the full 220-snapshot payload a second time
        # inside report_data_manifest.items[*].snapshots on the user_request
        # artifact when top-level input_payload["snapshots"] already carries
        # them. Keep bundle, context, and native_quant_auxiliary_recording.
        if input_payload.get("snapshots") and isinstance(
            input_payload.get("report_data_manifest"), dict
        ):
            dedup_manifest = dict(input_payload["report_data_manifest"])

            for field in ("items", "dependencies"):
                if isinstance(dedup_manifest.get(field), list):
                    dedup_manifest[field] = [
                        {
                            k: v
                            for k, v in item.items()
                            if k not in {"snapshots", "source_refs"}
                        }
                        if isinstance(item, dict)
                        else item
                        for item in dedup_manifest[field]
                    ]
            input_payload["report_data_manifest"] = dedup_manifest
    return input_payload


def intake_record(decision: RequestIntakeDecision) -> dict[str, object]:
    # Embedded adapters can supply a decision without a serializable intake record.
    if type(decision) is RequestIntakeDecision or hasattr(decision, "model_dump"):
        return {"request_intake": decision.model_dump(mode="json")}
    return {}


def graph_request_fields(
    graph: ExecutionGraph, intent: str | None
) -> dict[str, object]:
    required = graph.metadata.get("required_artifact_types")
    return {
        "domain_id": graph.domain_id,
        "objective": graph.objective,
        "intent": intent,
        "required_artifact_types": list(required) if required else [],
    }


def parse_turn_children(turn: Mapping[str, Any]) -> list[str]:
    return [
        str(item.get("child_turn_id"))
        for item in list(turn.get("child_turns") or ())
        if isinstance(item, dict) and item.get("child_turn_id")
    ]


def add_request_fields(
    request: RequestEnvelope, input_payload: dict[str, object]
) -> None:
    input_payload.setdefault("query", request.user_query)
    for key in (
        "symbols",
        "fund_codes",
        "fund_category",
        "portfolio_holdings",
        "benchmark_return",
        "rebalance_targets",
        "asset_class_targets",
        "drift_threshold",
        "fee_model",
        "requested_methods",
        "model_updates",
        "method_assumptions",
        "sector",
        "source_records",
        "snapshots",
        "source_refs",
        "market_data_bundle",
        "report_data_manifest",
        "holding_context",
    ):
        if key in request.slots and key not in input_payload:
            input_payload[key] = request.slots[key]


def write_core_request(
    root: Path,
    resolved_request: RequestEnvelope,
    effective_run_id: str,
    thread_id: str,
    execution_mode: str,
    decision: RequestIntakeDecision,
) -> RequestEnvelope:
    resolved_request = resolved_request.model_copy(
        update={
            "slots": {
                **dict(resolved_request.slots),
                "run_id": effective_run_id,
                "thread_id": thread_id,
            }
        }
    )
    write_json(
        root / "agent_os_request.json",
        {
            "run_id": effective_run_id,
            "thread_id": thread_id,
            "request": compact_persisted_request(resolved_request),
            "mode": execution_mode,
            "request_intake": decision.model_dump(mode="json"),
        },
    )
    return resolved_request


def domain_intake(domain_id: str, request: RequestEnvelope) -> RequestIntakeDecision:
    return RequestIntakeDecision(
        status="accepted",
        request_kind="domain_task",
        recommended_mode="graph",
        intent=request.intent,
        domain_id=domain_id,
        confidence=1.0,
    )


def domain_plan(
    manifest: DomainPackManifest,
    domain_id: str,
    objective: str,
    request: RequestEnvelope,
    input_artifacts: list[ArtifactDraft],
    required: list[str],
    preferred_capabilities: list[str] | None,
) -> CapabilityPlanningRequest:
    return CapabilityPlanningRequest(
        domain_id=domain_id,
        objective=objective,
        available_artifact_types=[
            artifact.artifact_type for artifact in input_artifacts
        ],
        required_artifact_types=required,
        allowed_tools=list(manifest.governance.allowed_tools),
        allowed_permissions=list(manifest.governance.allowed_permissions),
        preferred_capabilities=list(preferred_capabilities)
        if preferred_capabilities
        else [],
        token_budget=manifest.governance.token_budget,
        cost_budget=manifest.governance.cost_budget,
        metadata={
            "request_id": request.request_id,
            "intent": request.intent or f"domain:{domain_id}",
        },
    )


def _parse_required_artifacts(
    request: RequestEnvelope, manifest: DomainPackManifest
) -> tuple[list[str], str]:
    required = list(request.slots.get("required_artifact_types") or ())
    required_outputs_source = "request_slots"
    if not required:
        intent_definition = next(
            (
                item
                for item in manifest.intake.intents
                if item.intent_id == str(request.intent or "").strip()
            ),
            None,
        )
        intent_outputs = (
            list(intent_definition.output_artifact_types) if intent_definition else []
        )
        if intent_outputs:
            # Intent-specific delivery contracts must not inherit unrelated
            # report contracts such as research_report. The planner will
            # add the intent's specialist artifacts and any profile outputs.
            required = list(
                dict.fromkeys(
                    str(item).strip() for item in intent_outputs if str(item).strip()
                )
            )
            required_outputs_source = "intent_output_contract"
        else:
            required = [
                contract.artifact_type for contract in manifest.report_contracts
            ]
            required_outputs_source = "manifest_report_contract"

    return required, required_outputs_source


def initial_plan(
    request: RequestEnvelope,
    decision: RequestIntakeDecision,
    domain_id: str,
    manifest: DomainPackManifest,
) -> CapabilityPlanningRequest:
    required, required_outputs_source = _parse_required_artifacts(request, manifest)
    artifact_backed_keys = sorted(
        key for key in _ARTIFACT_BACKED_INTENT_INPUT_KEYS if key in request.slots
    )
    planning_slots = {
        key: value
        for key, value in dict(request.slots).items()
        if key not in _ARTIFACT_BACKED_INTENT_INPUT_KEYS
    }
    return CapabilityPlanningRequest(
        domain_id=domain_id,
        objective=request.user_query,
        available_artifact_types=list(
            request.slots.get("available_artifact_types") or ["user_request"]
        ),
        required_artifact_types=required,
        allowed_tools=list(manifest.governance.allowed_tools),
        allowed_permissions=list(manifest.governance.allowed_permissions),
        preferred_capabilities=list(request.slots.get("preferred_capabilities") or ()),
        token_budget=manifest.governance.token_budget,
        cost_budget=manifest.governance.cost_budget,
        metadata={
            "entry_protocol": "agent_os",
            "intent": str(request.intent or decision.intent or ""),
            "request_id": request.request_id,
            "intent_inputs": {
                "intent": request.intent,
                **planning_slots,
                **dict(request.constraints),
            },
            "artifact_backed_intent_input_keys": artifact_backed_keys,
            "request_constraints": dict(request.constraints),
            "required_outputs_source": required_outputs_source,
            "chat_dispatch": (
                dict(request.constraints["chat_dispatch"])
                if isinstance(request.constraints.get("chat_dispatch"), dict)
                else None
            ),
            "conversation_context": list(request.conversation_context),
        },
    )
