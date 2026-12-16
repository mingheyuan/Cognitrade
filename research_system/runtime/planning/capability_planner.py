from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict, cast

from research_system.common.records import parse_optional_record, parse_required_record
from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.schemas.artifacts import ArtifactRecord
from research_system.schemas.domain_pack import (
    CapabilityDefinition,
    CapabilityPlanningRequest,
    DomainPackManifest,
    MethodDefinition,
)
from research_system.schemas.execution_graph import (
    ArtifactPort,
    ExecutionGovernance,
    ExecutionGraph,
    ExecutionGraphPatch,
    ExecutionGraphPatchOperation,
    ExecutionNode,
)


def _artifact_content(artifact: Any) -> Mapping[str, Any]:
    """External planning callers may provide only a board reference."""
    if isinstance(artifact, ArtifactRecord):
        content = artifact.content
    else:
        content = artifact.content if isinstance(getattr(artifact, "content", None), dict) else {}
    return content


class CapabilityPlanningError(RuntimeError):
    pass


class _ProfileLimits(TypedDict, total=False):
    methods: list[str]
    max_duration_seconds: float
    deadline_policy: str
    max_cost_class: str
    max_latency_class: str
    token_budget: int
    allowed_capability_tags: list[str]


def _parse_intents(items: Iterable[object] | None) -> set[str]:
    return {str(item).strip() for item in items or () if str(item).strip()}


def _parse_method_ids(items: Iterable[object] | None) -> list[str]:
    return [str(item).strip().lower() for item in items or () if str(item).strip()]


def _parse_profile_defaults(manifest: DomainPackManifest) -> dict[str, object]:
    return dict(manifest.planner_policies.get("intent_profiles") or {})


@dataclass(frozen=True)
class _ProfileRequest:
    intent: str
    profile_intents: set[str]
    profile_intent: bool
    use_profile_defaults: bool
    raw_profile: object
    explicit: str

    @classmethod
    def from_request(
        cls,
        manifest: DomainPackManifest,
        request: CapabilityPlanningRequest,
        inputs: Mapping[str, object],
        intent: str,
        intents: set[str],
    ) -> _ProfileRequest:
        output_intents = _parse_intents(manifest.planner_policies.get("profile_output_intents"))
        raw_profile = inputs.get("research_profile") or request.metadata.get("research_profile")
        domain = intent.startswith("domain:")
        return cls(
            intent,
            intents,
            intent in intents or domain,
            intent in output_intents or domain,
            raw_profile,
            str(raw_profile or "").strip().lower(),
        )

    def default_for_intent(
        self, manifest: DomainPackManifest, defaults: Mapping[str, object]
    ) -> object:
        if self.profile_intent:
            return defaults.get(self.intent) or manifest.planner_policies.get("default_profile")
        return None


@dataclass(frozen=True)
class _PlanProfile:
    selected: str
    policy: _ProfileLimits
    deadline: str
    timeout: float | None

    @classmethod
    def from_request(
        cls,
        planner: CapabilityPlanner,
        manifest: DomainPackManifest,
        profile: _ProfileRequest,
        choice: object,
    ) -> _PlanProfile:
        selected = str(choice or "").strip().lower()
        planner._require_explicit_profile(
            manifest=manifest,
            intent=profile.intent,
            selected_profile=selected,
            explicit_profile=profile.explicit,
        )
        policies = manifest.planner_policies
        profiles = policies.get("research_profiles") or {}
        policy = cast(_ProfileLimits, dict(profiles.get(selected) or {}))
        deadline = str(policy.get("deadline_policy") or "default").strip().lower()
        if deadline not in {"default", "unbounded"}:
            raise ValueError(f"unsupported research profile deadline policy: {deadline}")
        timeout = (
            None
            if deadline == "unbounded"
            else policy.get("max_duration_seconds") or manifest.governance.timeout_seconds
        )
        return cls(selected, policy, deadline, timeout)

    def apply_limits(self, request: CapabilityPlanningRequest) -> CapabilityPlanningRequest:
        if not self.policy:
            return request
        return request.model_copy(
            update={
                "max_cost_class": self.policy.get("max_cost_class", request.max_cost_class),
                "max_latency_class": self.policy.get("max_latency_class", request.max_latency_class),
                "token_budget": self.policy.get("token_budget", request.token_budget),
                "allowed_capability_tags": list(
                    self.policy.get("allowed_capability_tags") or request.allowed_capability_tags
                ),
                "metadata": {
                    **request.metadata,
                    "research_profile": self.selected,
                    "profile_policy": self.policy,
                },
            }
        )


def _parse_progress_policy(manifest: DomainPackManifest) -> dict[str, object]:
    return dict(manifest.planner_policies.get("progress_policy") or {})


def _parse_preferred_capabilities(manifest: DomainPackManifest, intent: str) -> list[str]:
    intent_definition = next(
        (item for item in manifest.intake.intents if item.intent_id == intent),
        None,
    )
    configured = manifest.planner_policies.get("intent_capabilities") or {}
    return list(
        (intent_definition.candidate_capabilities if intent_definition else None)
        or configured.get(intent)
        or ()
    )


def _prefer_capabilities(
    request: CapabilityPlanningRequest, capabilities: list[str]
) -> CapabilityPlanningRequest:
    if not capabilities:
        return request
    return request.model_copy(
        update={
            "preferred_capabilities": list(
                dict.fromkeys([*request.preferred_capabilities, *capabilities])
            )
        }
    )


def _parse_intent_inputs(request: CapabilityPlanningRequest) -> dict[str, object]:
    return dict(request.metadata.get("intent_inputs") or {})


def _parse_choices(value: object) -> Iterable[object] | None:
    return [value] if isinstance(value, str) else cast(Iterable[object] | None, value)


@dataclass(frozen=True)
class _RequestedMethods:
    catalog: dict[str, MethodDefinition]
    names: list[str]
    supplied: bool

    @classmethod
    def from_request(
        cls, manifest: DomainPackManifest, inputs: Mapping[str, object]
    ) -> _RequestedMethods:
        catalog = manifest.method_definitions()
        choices = _parse_choices(inputs.get("requested_methods") or inputs.get("methodologies"))
        return cls(catalog, _parse_method_ids(choices), bool(choices))

    def validate(self) -> None:
        unknown = sorted(set(self.names) - self.catalog.keys())
        if unknown:
            raise CapabilityPlanningError(f"unknown Pack method contract(s): {', '.join(unknown)}")


def _parse_declared_outputs(
    manifest: DomainPackManifest, request: CapabilityPlanningRequest, intent: str
) -> list[str]:
    required = list(dict.fromkeys(request.required_artifact_types))
    definition = next((item for item in manifest.intake.intents if item.intent_id == intent), None)
    intent_outputs = manifest.planner_policies.get("intent_outputs") or {}
    declared = [
        *(definition.output_artifact_types if definition else ()),
        *(intent_outputs.get(intent) or ()),
    ]
    for name in dict.fromkeys(declared):
        if name not in required:
            required.append(str(name))
    return required


def _parse_output_names(items: Iterable[object] | None) -> list[str]:
    return [str(item).strip() for item in items or () if str(item).strip()]


def _select_outputs(
    manifest: DomainPackManifest,
    required: list[str],
    inputs: Mapping[str, object],
    methods: _RequestedMethods,
    profile: _ProfileRequest,
    output_profile: object,
) -> list[str]:
    explicit = _parse_choices(
        inputs.get("required_artifact_types") or inputs.get("research_deliverables")
    )
    if explicit:
        selected = _parse_output_names(explicit)
    elif methods.names:
        # A method replaces the default report only for a profile intent.
        if profile.profile_intent:
            required = [name for name in required if name != "research_report"]
        selected = [
            output
            for method in methods.names
            for output in methods.catalog[method].output_artifact_types
        ]
    elif profile.use_profile_defaults:
        selected = _parse_profile_outputs(manifest, output_profile)
    else:
        return required
    for name in selected:
        if name not in required:
            required.append(name)
    return required


def _parse_profile_outputs(manifest: DomainPackManifest, output_profile: object) -> list[str]:
    profiles = manifest.planner_policies.get("profile_outputs") or {}
    name = str(output_profile or "").strip().lower()
    return _parse_output_names(profiles.get(name))


@dataclass(frozen=True)
class _OutputPlan:
    required: list[str]
    methods: _RequestedMethods
    profile: _ProfileRequest
    defaults: dict[str, object] | None

    @classmethod
    def from_request(
        cls, manifest: DomainPackManifest, request: CapabilityPlanningRequest
    ) -> _OutputPlan:
        intent = str(request.metadata.get("intent") or "").strip()
        inputs = _parse_intent_inputs(request)
        required = _parse_declared_outputs(manifest, request, intent)
        intents = _parse_intents(manifest.planner_policies.get("profile_intents"))
        profile = _ProfileRequest.from_request(manifest, request, inputs, intent, intents)
        output_profile = request.metadata.get("research_profile") or inputs.get("research_profile")
        defaults = None
        if not output_profile and profile.profile_intent:
            defaults = _parse_profile_defaults(manifest)
            output_profile = profile.default_for_intent(manifest, defaults)
        methods = _RequestedMethods.from_request(manifest, inputs)
        methods.validate()
        outputs = _select_outputs(manifest, required, inputs, methods, profile, output_profile)
        return cls(outputs, methods, profile, defaults)


def _plan_governance(
    manifest: DomainPackManifest,
    request: CapabilityPlanningRequest,
    required_outputs: list[str],
    method_gate_ids: list[str],
    profile_timeout_seconds: float | None,
) -> ExecutionGovernance:
    required_gate_ids = list(
        dict.fromkeys(
            [
                gate.gate_id
                for gate in manifest.quality_gates
                if gate.blocking and gate.artifact_type in required_outputs
            ]
        )
    )
    required_gate_ids = list(dict.fromkeys([*required_gate_ids, *method_gate_ids]))
    return manifest.governance.model_copy(
        update={
            "required_gate_ids": required_gate_ids,
            "token_budget": request.token_budget or manifest.governance.token_budget,
            "timeout_seconds": profile_timeout_seconds,
            "cost_budget": (
                request.cost_budget
                if request.cost_budget is not None
                else manifest.governance.cost_budget
            ),
        }
    )


@dataclass
class _GraphAssembly:
    planner: CapabilityPlanner
    manifest: DomainPackManifest
    request: CapabilityPlanningRequest
    inputs: dict[str, object]
    method_catalog: dict[str, MethodDefinition]
    selected_method_ids: list[str]
    available: set[str]
    available_refs: list[dict[str, object]]
    required_outputs: list[str]
    selected_by_type: dict[str, str] = field(init=False, default_factory=dict)
    selected_by_subagent: dict[str, ExecutionNode] = field(init=False, default_factory=dict)
    decisions: list[dict[str, object]] = field(init=False, default_factory=list)
    resolving: set[str] = field(init=False, default_factory=set)

    def build_nodes(self) -> list[ExecutionNode]:
        for artifact_type in self.required_outputs:
            self.resolve_artifact(artifact_type)
        return [
            ExecutionNode(
                node_id="domain_task",
                node_kind="compound",
                capability=f"{self.manifest.domain_id}.task",
                objective=self.request.objective,
                expansion_policy="eager",
                metadata={
                    "domain_id": self.manifest.domain_id,
                    "domain_version": self.manifest.version,
                },
            ),
            *self.selected_by_subagent.values(),
        ]

    def method_gate_ids(self) -> list[str]:
        return [
            gate_id
            for node in self.selected_by_subagent.values()
            for gate_id in node.metadata["method_gate_ids"]
        ]

    def resolve_artifact(self, artifact_type: str) -> str | None:
        if artifact_type in self.available:
            return None
        if artifact_type in self.selected_by_type:
            return self.selected_by_type[artifact_type]
        if artifact_type in self.resolving:
            raise CapabilityPlanningError(f"capability artifact cycle: {artifact_type}")
        self.resolving.add(artifact_type)
        try:
            capability = self.select_producer(artifact_type)
            existing = self.selected_by_subagent.get(capability.subagent_type)
            if existing is not None:
                for produced in capability.produces:
                    self.selected_by_type.setdefault(produced.artifact_type, existing.node_id)
                return existing.node_id

            node = self.build_node(capability)
            self.selected_by_subagent[capability.subagent_type] = node
            for produced in capability.produces:
                self.selected_by_type[produced.artifact_type] = node.node_id
            return node.node_id
        finally:
            self.resolving.remove(artifact_type)

    def select_producer(self, artifact_type: str) -> CapabilityDefinition:
        request = self.request
        candidates = self.planner._candidate_producers(
            request=request,
            artifact_type=artifact_type,
        )
        if not candidates:
            raise CapabilityPlanningError(
                f"no capability can produce required artifact: {artifact_type}"
            )
        capability = candidates[0]
        self.decisions.append(
            {
                "artifact_type": artifact_type,
                "selected_capability": capability.capability,
                "selected_subagent_type": capability.subagent_type,
                "candidates": [
                    {
                        "capability": item.capability,
                        "subagent_type": item.subagent_type,
                        "cost_class": item.cost_class,
                        "latency_class": item.latency_class,
                        "reliability": item.reliability,
                        "preferred": item.capability in request.preferred_capabilities,
                    }
                    for item in candidates
                ],
                "reason": "selected by capability constraints, preference, cost, latency and reliability",
            }
        )
        return capability

    def bind_inputs(self, capability: CapabilityDefinition) -> tuple[list[str], list[ArtifactPort]]:
        dependencies: list[str] = []
        consumes: list[ArtifactPort] = []
        for consumed in capability.consumes:
            required_input = consumed.required or consumed.artifact_type in self.required_outputs
            selector = dict(consumed.selector)
            if required_input:
                producer_node_id = self.resolve_artifact(consumed.artifact_type)
                if producer_node_id and producer_node_id not in dependencies:
                    dependencies.append(producer_node_id)
                if producer_node_id:
                    selector["producer_node_id"] = producer_node_id
            consumes.append(
                consumed.model_copy(
                    update={
                        "required": required_input,
                        "selector": selector,
                    },
                    deep=True,
                )
            )
        return dependencies, consumes

    def build_node(self, capability: CapabilityDefinition) -> ExecutionNode:
        dependencies, consumes = self.bind_inputs(capability)
        request, manifest = self.request, self.manifest
        node_id = self.planner._node_id(capability.subagent_type, self.selected_by_subagent)
        return ExecutionNode(
            node_id=node_id,
            node_kind="subagent",
            executor=capability.subagent_type,
            capability=capability.capability,
            parent_node_id="domain_task",
            objective=capability.description or capability.capability,
            inputs=dict(self.inputs),
            input_artifact_ids=self.planner._select_available_artifact_ids(
                capability.consumes,
                self.available_refs,
            ),
            consumes=consumes,
            produces=[port.model_copy(deep=True) for port in capability.produces],
            depends_on=dependencies,
            failure_mode=capability.failure_mode,
            max_attempts=(
                min(
                    manifest.governance.max_retries_per_node,
                    capability.max_retries,
                )
                + 1
                if capability.max_retries is not None
                else manifest.governance.max_retries_per_node + 1
            ),
            replayable=capability.replayable,
            cache_scope=capability.cache_scope,
            cache_key=":".join(
                value
                for value in (
                    capability.capability,
                    capability.capability_version,
                    str(capability.methodology_version or ""),
                    str(capability.policy_version or ""),
                    str(request.metadata.get("research_profile") or ""),
                )
                if value
            ),
            idempotency_key=capability.idempotency_key_template,
            parallel_safe=capability.parallel_safe,
            max_concurrency=capability.max_concurrency,
            tools=list(capability.tools),
            permissions=list(capability.permissions),
            estimated_tokens=capability.estimated_tokens,
            estimated_cost=capability.estimated_cost,
            side_effect_level=capability.side_effect_level,
            metadata=self.node_metadata(capability),
        )

    def node_metadata(self, capability: CapabilityDefinition) -> dict[str, object]:
        manifest, request = self.manifest, self.request
        methods = []
        if any(output.artifact_type in self.required_outputs for output in capability.produces):
            methods = [
                method
                for method in self.method_catalog.values()
                if method.capability == capability.capability
                and (not self.selected_method_ids or method.method_id in self.selected_method_ids)
            ]
        return {
            "domain_id": manifest.domain_id,
            "domain_version": manifest.version,
            "tools": list(capability.tools),
            "permissions": list(capability.permissions),
            "cost_class": capability.cost_class,
            "latency_class": capability.latency_class,
            "reliability": capability.reliability,
            "side_effect_level": capability.side_effect_level,
            "requires_llm": capability.requires_llm,
            "implementation": capability.implementation,
            "max_retries": capability.max_retries,
            "timeout_seconds": capability.timeout_seconds,
            "capability_version": capability.capability_version,
            "freshness_ttl_seconds": capability.freshness_ttl_seconds,
            "data_period_policy": dict(capability.data_period_policy),
            "methodology_version": capability.methodology_version,
            "policy_version": capability.policy_version,
            "research_profile": request.metadata.get("research_profile"),
            "method_contracts": [
                {
                    "method_id": method.method_id,
                    "version": method.version,
                    "required_inputs": [
                        item.model_dump(mode="json") for item in method.required_inputs
                    ],
                    "required_gate_ids": list(method.required_gate_ids),
                    "allowed_quality_statuses": list(method.allowed_quality_statuses),
                    "result_equivalence": dict(method.result_equivalence),
                }
                for method in methods
            ],
            "method_input_requirements": [
                requirement.model_dump(mode="json")
                for method in methods
                for requirement in method.required_inputs
            ],
            "method_gate_ids": list(
                dict.fromkeys(gate_id for method in methods for gate_id in method.required_gate_ids)
            ),
        }


class CapabilityPlanner:
    def __init__(self, registry: DomainPackRegistry) -> None:
        self.registry = registry

    def build_lazy_graph(self, request: CapabilityPlanningRequest) -> ExecutionGraph:
        """Create the root compound and defer leaf selection to a safe point."""
        requested_version = str(request.metadata.get("domain_version") or "").strip() or None
        manifest = self.registry.get(request.domain_id, version=requested_version)
        plan = _OutputPlan.from_request(manifest, request)
        required_outputs, methods, profile = plan.required, plan.methods, plan.profile
        metadata = dict(request.metadata)
        # Lazy expansion validates outputs before reading any unused profile defaults.
        policies = plan.defaults if plan.defaults is not None else _parse_profile_defaults(manifest)
        choice = profile.raw_profile or profile.default_for_intent(manifest, policies)
        limits = _PlanProfile.from_request(self, manifest, profile, choice)
        defaults = limits.policy.get("methods") if profile.use_profile_defaults else None
        selected_method_ids = methods.names if methods.supplied else _parse_method_ids(defaults)
        metadata.update(
            {
                "domain_version": manifest.version,
                "available_artifact_types": sorted(set(request.available_artifact_types)),
                "available_artifact_refs": [dict(ref) for ref in request.available_artifact_refs],
                "required_artifact_types": required_outputs,
                "research_profile": limits.selected or None,
                "requested_research_profile": profile.explicit or None,
                "selected_research_profile": limits.selected or None,
                "deadline_policy": limits.deadline,
                "profile_selection_reason": self._profile_selection_reason(
                    metadata=metadata,
                    intent=profile.intent,
                    selected_profile=limits.selected,
                    profile_intents=profile.profile_intents,
                ),
                "profile_intents": sorted(profile.profile_intents),
                "selected_method_ids": selected_method_ids,
                "profile_policy": limits.policy,
                "progress_policy": _parse_progress_policy(manifest),
                "planner": "capability_contract_lazy",
                "planning_request": request.model_dump(mode="json"),
            }
        )
        method_gate_ids = [
            gate_id
            for method in methods.catalog.values()
            if any(output in required_outputs for output in method.output_artifact_types)
            and (not selected_method_ids or method.method_id in selected_method_ids)
            for gate_id in method.required_gate_ids
        ]
        governance = _plan_governance(
            manifest, request, required_outputs, method_gate_ids, limits.timeout
        )
        return ExecutionGraph(
            domain_id=manifest.domain_id,
            objective=request.objective,
            intent=str(metadata.get("intent") or "") or None,
            strategy="dynamic",
            governance=governance,
            nodes=[
                ExecutionNode(
                    node_id="domain_task",
                    node_kind="compound",
                    capability=f"{manifest.domain_id}.task",
                    objective=request.objective,
                    expansion_policy="lazy",
                    metadata={
                        "domain_id": manifest.domain_id,
                        "domain_version": manifest.version,
                        "planning_request": request.model_dump(mode="json"),
                    },
                )
            ],
            metadata=metadata,
        )

    def build_graph(self, request: CapabilityPlanningRequest) -> ExecutionGraph:
        requested_version = str(request.metadata.get("domain_version") or "").strip() or None
        manifest = self.registry.get(request.domain_id, version=requested_version)
        intent = str(request.metadata.get("intent") or "").strip()
        inputs = _parse_intent_inputs(request)
        intents = _parse_intents(manifest.planner_policies.get("profile_intents"))
        defaults = _parse_profile_defaults(manifest)
        profile = _ProfileRequest.from_request(manifest, request, inputs, intent, intents)
        default_profile = profile.default_for_intent(manifest, defaults)
        limits = _PlanProfile.from_request(self, manifest, profile, profile.explicit or default_profile)
        request = limits.apply_limits(request)
        request = _prefer_capabilities(request, _parse_preferred_capabilities(manifest, profile.intent))
        methods = _RequestedMethods.from_request(manifest, inputs)
        profile_methods = _parse_method_ids(
            limits.policy.get("methods") if profile.use_profile_defaults else None
        )
        selected_method_ids = methods.names or profile_methods
        methods.validate()
        request = _prefer_capabilities(
            request, [methods.catalog[name].capability for name in methods.names]
        )
        available = set(request.available_artifact_types)
        available_refs = [dict(ref) for ref in request.available_artifact_refs]
        required = _parse_declared_outputs(manifest, request, intent)
        output_profile = request.metadata.get("research_profile") or inputs.get("research_profile")
        required_outputs = _select_outputs(
            manifest, required, inputs, methods, profile, output_profile or default_profile
        )
        assembly = _GraphAssembly(
            planner=self,
            manifest=manifest,
            request=request,
            inputs=inputs,
            method_catalog=methods.catalog,
            selected_method_ids=selected_method_ids,
            available=available,
            available_refs=available_refs,
            required_outputs=required_outputs,
        )
        nodes = assembly.build_nodes()
        governance = _plan_governance(
            manifest, request, required_outputs, assembly.method_gate_ids(), limits.timeout
        )
        return ExecutionGraph(
            domain_id=manifest.domain_id,
            objective=request.objective,
            strategy="dynamic",
            nodes=nodes,
            governance=governance,
            metadata={
                "domain_version": manifest.version,
                "available_artifact_types": sorted(available),
                "required_artifact_types": required_outputs,
                "planner": "capability_contract",
                "capability_selections": assembly.decisions,
                "requested_research_profile": profile.explicit or None,
                "selected_research_profile": limits.selected or None,
                "deadline_policy": limits.deadline,
                "profile_selection_reason": self._profile_selection_reason(
                    metadata={
                        **dict(request.metadata),
                        "requested_research_profile": profile.explicit or None,
                    },
                    intent=profile.intent,
                    selected_profile=limits.selected,
                    profile_intents=profile.profile_intents,
                ),
                "profile_intents": sorted(profile.profile_intents),
                "profile_policy": limits.policy,
                "progress_policy": _parse_progress_policy(manifest),
                "requested_methods": methods.names,
                "selected_method_ids": selected_method_ids,
                **request.metadata,
            },
        )

    @staticmethod
    def _require_explicit_profile(
        *,
        manifest: DomainPackManifest,
        intent: str,
        selected_profile: str,
        explicit_profile: str,
    ) -> None:
        """Reject profile-required Pack intents that rely on a hidden default."""

        intent_definition = next(
            (item for item in manifest.intake.intents if item.intent_id == intent),
            None,
        )
        requires_profile = bool(
            intent_definition and "research_profile" in intent_definition.required_slots
        )
        if requires_profile and not explicit_profile:
            raise CapabilityPlanningError("research_profile is required; choose lite, medium or deep")
        if requires_profile and selected_profile not in {"lite", "medium", "deep"}:
            raise CapabilityPlanningError("research_profile must be lite, medium or deep")

    @staticmethod
    def _required_artifact_types(
        manifest: DomainPackManifest,
        request: CapabilityPlanningRequest,
    ) -> list[str]:
        return _OutputPlan.from_request(manifest, request).required

    @staticmethod
    def _profile_selection_reason(
        *,
        metadata: Mapping[str, object],
        intent: str,
        selected_profile: str,
        profile_intents: set[str] | None = None,
    ) -> str:
        intent_inputs = cast(Mapping[str, object] | None, metadata.get("intent_inputs"))
        explicit = (
            str(
                (intent_inputs.get("research_profile") if intent_inputs else None)
                or metadata.get("requested_research_profile")
                or ""
            )
            .strip()
            .lower()
        )
        if explicit and explicit == selected_profile:
            return "user_explicit_profile"
        if selected_profile:
            return "request_constraint_profile"
        return "no_profile_selected"

    @staticmethod
    def usable_artifact_types(
        artifacts: Iterable[ArtifactRecord],
        *,
        allow_degraded: bool = False,
        allow_assumption_only: bool = False,
    ) -> set[str]:
        """Return only active, fresh, quality-compatible Board artifacts."""
        return {
            str(artifact.artifact_type)
            for artifact in artifacts
            if CapabilityPlanner._artifact_is_usable(
                artifact,
                allow_degraded=allow_degraded,
                allow_assumption_only=allow_assumption_only,
            )
        }

    @staticmethod
    def usable_artifact_refs(
        artifacts: Iterable[ArtifactRecord],
        *,
        allow_degraded: bool = False,
        allow_assumption_only: bool = False,
    ) -> list[dict[str, object]]:
        """Return concrete, compatible Board references for graph planning."""

        refs: list[dict[str, object]] = []
        for artifact in artifacts:
            if not CapabilityPlanner._artifact_is_usable(
                artifact,
                allow_degraded=allow_degraded,
                allow_assumption_only=allow_assumption_only,
            ):
                continue
            content = _artifact_content(artifact)
            refs.append(
                {
                    "artifact_id": str(artifact.artifact_id),
                    "artifact_type": str(artifact.artifact_type),
                    "schema_version": str(artifact.schema_version),
                    "snapshot_type": str(
                        content.get("dimension")
                        or content.get("snapshot_type")
                        or artifact.metadata.get("snapshot_type")
                        or artifact.metadata.get("dimension")
                        or ""
                    ),
                    # Keep the old selector key in planning telemetry while
                    # the canonical content field is snapshot_type.
                    "dimension": str(
                        content.get("dimension")
                        or content.get("snapshot_type")
                        or artifact.metadata.get("snapshot_type")
                        or artifact.metadata.get("dimension")
                        or ""
                    ),
                    "scope": str(content.get("scope") or artifact.metadata.get("scope") or ""),
                    "symbol": str(content.get("symbol") or ""),
                    "quality_status": CapabilityPlanner._artifact_quality_status(
                        artifact_type=str(artifact.artifact_type),
                        content=content,
                        metadata=(artifact.metadata or {}),
                    ),
                    "content_hash": artifact.content_hash,
                    "run_id": artifact.run_id,
                }
            )
        return refs

    @staticmethod
    def _artifact_is_usable(
        artifact: object,
        *,
        allow_degraded: bool,
        allow_assumption_only: bool,
    ) -> bool:
        # External references can omit status, metadata or time. Reject inactive ones before reading content.
        status = artifact.status if isinstance(artifact, ArtifactRecord) else getattr(artifact, "status", None)
        if status != "active":
            return False
        content = _artifact_content(artifact)
        if isinstance(artifact, ArtifactRecord):
            artifact_type = artifact.artifact_type
            metadata = artifact.metadata
        else:
            artifact_type = str(getattr(artifact, "artifact_type", ""))
            metadata = getattr(artifact, "metadata", {}) or {}
        quality_status = CapabilityPlanner._artifact_quality_status(
            artifact_type=artifact_type, content=content, metadata=metadata,
        )
        if quality_status in {"data_gap", "degraded"} and not allow_degraded:
            return False
        if quality_status == "assumption_only" and not allow_assumption_only:
            return False
        if list(content.get("data_gap") or []) and not allow_degraded:
            return False
        if not isinstance(artifact, ArtifactRecord):
            # External metadata may be supplied lazily after the quality decision.
            metadata = getattr(artifact, "metadata", {}) or {}
        ttl_value = metadata.get("freshness_ttl_seconds")
        try:
            ttl = int(ttl_value) if ttl_value is not None else None
        except (TypeError, ValueError):
            ttl = None
        if ttl == 0:
            return False
        if ttl is not None:
            created_at = (
                artifact.created_at if isinstance(artifact, ArtifactRecord)
                else getattr(artifact, "created_at", None)
            )
            if created_at is None or (created_at + timedelta(seconds=ttl)) <= datetime.now(timezone.utc):
                return False
        return True

    @staticmethod
    def _artifact_quality_status(
        *, artifact_type: str, content: Mapping[str, Any], metadata: Mapping[str, Any] | None = None
    ) -> str:
        """Collapse nested Pack quality without losing per-dimension gaps."""

        declared = str(
            content.get("quality_status")
            or content.get("status")
            or content.get("data_quality")
            or (metadata or {}).get("quality_status")
            or ""
        ).strip().lower()
        if declared in {"data_gap", "degraded", "assumption_only"}:
            return declared
        if artifact_type == "stock_snapshot_bundle":
            supplied = content.get("collection")
            collection = supplied if isinstance(supplied, dict) else {}
            collection_status = str(
                collection.get("quality_status")
                or ("degraded" if collection.get("degraded") else "")
                or ""
            ).strip().lower()
            if collection_status in {"data_gap", "degraded", "assumption_only"}:
                return collection_status
            rows = [row for row in list(content.get("snapshots") or []) if isinstance(row, dict)]
            statuses = {
                CapabilityPlanner._artifact_quality_status(
                    artifact_type="snapshot",
                    content=row,
                )
                for row in rows
            }
            if rows and statuses and statuses.issubset({"data_gap", "assumption_only"}):
                return "data_gap"
            if "degraded" in statuses or "data_gap" in statuses:
                return "degraded"
            if "assumption_only" in statuses:
                return "assumption_only"
        if list(content.get("data_gap") or []):
            return "degraded"
        return "available"

    def _candidate_producers(
        self,
        *,
        request: CapabilityPlanningRequest,
        artifact_type: str,
    ) -> list[CapabilityDefinition]:
        allowed_tools = set(request.allowed_tools)
        allowed_permissions = set(request.allowed_permissions)
        allowed_side_effects = set(request.allowed_side_effect_levels)
        allowed_capability_tags = set(request.allowed_capability_tags)
        preferred = set(request.preferred_capabilities)
        excluded_subagent_types = {
            str(item).strip()
            for item in request.metadata.get("exclude_subagent_types") or []
            if str(item).strip()
        }
        fallback_priority = [
            str(item).strip()
            for item in request.metadata.get("fallback_priority") or []
            if str(item).strip()
        ]
        fallback_rank = {
            item: index for index, item in enumerate(fallback_priority)
        }
        intent = str(request.metadata.get("intent") or "").strip()
        candidates = []
        cost_rank = {"low": 0, "medium": 1, "high": 2}
        latency_rank = {"low": 0, "medium": 1, "high": 2}
        for capability in self.registry.capabilities(
            domain_id=request.domain_id,
            produces=artifact_type,
            version=(str(request.metadata.get("domain_version") or "").strip() or None),
        ):
            if capability.subagent_type in excluded_subagent_types:
                continue
            intent_tags = {
                tag.split(":", 1)[1]
                for tag in capability.tags
                if tag.startswith("intent:") and ":" in tag
            }
            if intent_tags and intent not in intent_tags:
                continue
            capability_profile_tags = {
                tag for tag in capability.tags if str(tag).startswith("profile:")
            }
            if capability_profile_tags and (
                not allowed_capability_tags
                or not (capability_profile_tags & allowed_capability_tags)
            ):
                continue
            if capability.side_effect_level not in allowed_side_effects:
                continue
            if allowed_tools and not set(capability.tools).issubset(allowed_tools):
                continue
            if (
                capability.permissions
                and allowed_permissions
                and not set(capability.permissions).issubset(allowed_permissions)
            ):
                continue
            if cost_rank[capability.cost_class] > cost_rank[request.max_cost_class]:
                continue
            if latency_rank[capability.latency_class] > latency_rank[request.max_latency_class]:
                continue
            if capability.reliability < request.minimum_reliability:
                continue
            candidates.append(capability)
        candidates.sort(
            key=lambda item: (
                0 if item.capability in preferred else 1,
                fallback_rank.get(item.capability, fallback_rank.get(item.subagent_type, len(fallback_rank))),
                cost_rank[item.cost_class],
                latency_rank[item.latency_class],
                -item.reliability,
                item.subagent_type,
            )
        )
        return candidates

    @staticmethod
    def _select_available_artifact_ids(
        consumes: list[ArtifactPort],
        available_refs: list[dict[str, object]],
    ) -> list[str]:
        """Bind graph inputs to concrete Board Artifact IDs when available."""

        selected: list[str] = []
        for port in consumes:
            matches = [
                ref for ref in available_refs
                if CapabilityPlanner._artifact_ref_matches_port(ref, port)
            ]
            if not port.multiple:
                matches = matches[-1:]
            for ref in matches:
                artifact_id = str(ref.get("artifact_id") or "").strip()
                if artifact_id and artifact_id not in selected:
                    selected.append(artifact_id)
        return selected

    @staticmethod
    def _artifact_ref_matches_port(ref: dict[str, object], port: ArtifactPort) -> bool:
        if str(ref.get("artifact_type") or "") != str(port.artifact_type):
            return False
        schema_version = str(port.schema_version or "1")
        if str(ref.get("schema_version") or "1") != schema_version:
            return False
        selector = port.selector
        for key, expected in selector.items():
            if key == "dimensions":
                actual = str(ref.get("snapshot_type") or ref.get("dimension") or "")
                if actual not in {str(item) for item in list(expected or [])}:
                    return False
                continue
            if key == "quality_status":
                if str(ref.get("quality_status") or "") not in {
                    str(item) for item in list(expected or [])
                }:
                    return False
                continue
            if str(ref.get(key) or "") != str(expected):
                return False
        return True

    @staticmethod
    def _node_id(subagent_type: str, selected: dict[str, ExecutionNode]) -> str:
        base = subagent_type.replace(".", "_").replace("-", "_")
        node_id = base
        suffix = 2
        existing_ids = {node.node_id for node in selected.values()}
        while node_id in existing_ids:
            node_id = f"{base}_{suffix}"
            suffix += 1
        return node_id


class _ArtifactPolicy(TypedDict):
    allow_degraded: bool
    allow_assumption_only: bool


def _parse_artifact_policy(
    request: CapabilityPlanningRequest, graph: ExecutionGraph
) -> _ArtifactPolicy:
    return {
        "allow_degraded": bool(
            request.metadata.get("allow_degraded_artifacts")
            or graph.metadata.get("allow_degraded_artifacts")
        ),
        "allow_assumption_only": bool(
            request.metadata.get("allow_assumption_only_artifacts")
            or graph.metadata.get("allow_assumption_only_artifacts")
        ),
    }


def _insert_new_nodes(
    graph: ExecutionGraph, candidate: ExecutionGraph, parent_id: str | None, reason: str
) -> list[ExecutionGraphPatchOperation]:
    existing = {node.node_id for node in graph.nodes}
    return [
        ExecutionGraphPatchOperation(
            op_type="insert_node",
            node=node.model_copy(update={"parent_node_id": parent_id}, deep=True),
            reason=reason,
        )
        for node in candidate.nodes
        if node.node_kind == "subagent" and node.node_id not in existing
    ]


@dataclass(frozen=True)
class _FrontierControls:
    requested_artifacts: list[str]
    preferred_capabilities: list[str]
    retry_targets: list[str]

    @classmethod
    def from_request(cls, graph: ExecutionGraph) -> _FrontierControls:
        controls = [
            row for row in graph.metadata.get("control_requests") or () if isinstance(row, dict)
        ]
        requested = [
            name
            for row in controls
            for name in _parse_output_names(row.get("requested_artifact_types"))
        ]
        preferred = [
            name for row in controls for name in _parse_output_names(row.get("preferred_capabilities"))
        ]
        targets = [
            target
            for row in controls
            if row.get("kind") == "request_retry"
            and (target := str(row.get("target_node_id") or "").strip())
        ]
        return cls(requested, preferred, list(dict.fromkeys(targets)))

    def retry_patch(self, revision: int) -> ExecutionGraphPatch:
        return ExecutionGraphPatch(
            base_revision=revision,
            decision_type="continue",
            policy_source="hybrid",
            operations=[
                ExecutionGraphPatchOperation(
                    op_type="rerun_from",
                    target_node_id=node_id,
                    reason="Subagent requested a governed retry at the next safe point.",
                )
                for node_id in self.retry_targets
            ],
            notes=["Applied Subagent retry request at a safe point."],
        )

    def apply_preferences(self, request: CapabilityPlanningRequest) -> CapabilityPlanningRequest:
        if not self.requested_artifacts and not self.preferred_capabilities:
            return request
        return request.model_copy(
            update={
                "required_artifact_types": list(
                    dict.fromkeys([*request.required_artifact_types, *self.requested_artifacts])
                ),
                "preferred_capabilities": list(
                    dict.fromkeys([*request.preferred_capabilities, *self.preferred_capabilities])
                ),
            }
        )


class CapabilityDynamicPlanner:
    """Materialize the next graph frontier from the current Board state."""

    def __init__(self, planner: CapabilityPlanner) -> None:
        self.planner = planner

    def expand_compound(
        self,
        *,
        graph: ExecutionGraph,
        compound: ExecutionNode,
        artifacts: list[ArtifactRecord],
    ) -> ExecutionGraphPatch:
        payload = compound.metadata.get("planning_request") or graph.metadata.get("planning_request")
        payload = parse_required_record(payload, lambda: CapabilityPlanningError(f"lazy compound has no planning request: {compound.node_id}"))
        request = CapabilityPlanningRequest.model_validate(payload)
        policy = _parse_artifact_policy(request, graph)
        available = {
            *request.available_artifact_types,
            *self.planner.usable_artifact_types(
                artifacts,
                **policy,
            ),
        }
        usable_refs = self.planner.usable_artifact_refs(
            artifacts,
            **policy,
        )
        request = request.model_copy(
            update={
                "available_artifact_types": sorted(available),
                "available_artifact_refs": [
                    *request.available_artifact_refs,
                    *usable_refs,
                ],
                "metadata": {
                    **request.metadata,
                    "domain_version": graph.metadata.get("domain_version"),
                },
            }
        )
        materialized = self.planner.build_graph(request)
        operations = _insert_new_nodes(
            graph, materialized, compound.node_id, "capability planner materialized the next frontier"
        )
        if not operations:
            raise CapabilityPlanningError(
                f"lazy compound produced no executable capabilities: {compound.node_id}"
            )
        return ExecutionGraphPatch(
            base_revision=graph.revision,
            decision_type="continue",
            policy_source="hybrid",
            operations=operations,
            notes=[
                "Materialized from current task, installed capability catalog, and Board artifacts.",
            ],
        )

    def evaluate_frontier(
        self,
        *,
        graph: ExecutionGraph,
        frontier: list[ExecutionNode],
        artifacts: list[ArtifactRecord],
    ) -> ExecutionGraphPatch | None:
        """Ask the capability catalog for a replacement when a required output is absent."""
        payload = parse_optional_record(graph.metadata.get("planning_request"))
        if payload is None:
            return None
        request = CapabilityPlanningRequest.model_validate(payload)
        request = request.model_copy(
            update={
                "metadata": {
                    **request.metadata,
                    "domain_version": graph.metadata.get("domain_version"),
                }
            }
        )
        controls = _FrontierControls.from_request(graph)
        if controls.retry_targets:
            return controls.retry_patch(graph.revision)
        request = controls.apply_preferences(request)
        active_types = self.planner.usable_artifact_types(
            artifacts, **_parse_artifact_policy(request, graph)
        )
        version = str(request.metadata.get("domain_version") or "").strip() or None
        manifest = self.planner.registry.get(request.domain_id, version=version)
        required = self.planner._required_artifact_types(manifest, request)
        missing = [name for name in required if name not in active_types]
        if not missing:
            return None
        request = self._exclude_failed_subagents(request, graph, version)
        request = request.model_copy(
            update={
                "available_artifact_types": sorted(active_types),
                "required_artifact_types": missing,
            }
        )
        try:
            candidate_graph = self.planner.build_graph(request)
        except CapabilityPlanningError:
            # The current graph remains valid when no replacement satisfies its constraints.
            logging.getLogger(__name__).info(
                "No replacement plan for revision %d with %d missing outputs",
                graph.revision,
                len(missing),
            )
            return None
        parent_id = next(
            (node.node_id for node in graph.nodes if node.node_kind == "compound"),
            None,
        )
        operations = _insert_new_nodes(
            graph, candidate_graph, parent_id, f"执行前沿结束后仍缺少必需产物：{','.join(missing)}"
        )
        if not operations:
            return None
        return ExecutionGraphPatch(
            base_revision=graph.revision,
            decision_type="replan",
            policy_source="hybrid",
            operations=operations,
            notes=["Planner evaluated the Board at a safe point and added a replacement frontier."],
        )

    def _exclude_failed_subagents(
        self, request: CapabilityPlanningRequest, graph: ExecutionGraph, version: str | None
    ) -> CapabilityPlanningRequest:
        failed_subagents = [
            node.executor
            for node in graph.nodes
            if node.node_kind == "subagent" and node.status == "failed" and node.executor
        ]
        if not failed_subagents:
            return request
        fallback_priority: list[str] = []
        for failed_subagent in failed_subagents:
            failed_definition = next(
                (
                    item
                    for item in self.planner.registry.capabilities(
                        domain_id=request.domain_id,
                        version=version,
                    )
                    if item.subagent_type == failed_subagent
                ),
                None,
            )
            if failed_definition is None:
                continue
            fallback_priority.extend(failed_definition.fallback_capabilities)
            fallback_priority.extend(failed_definition.fallback_subagent_types)
        return request.model_copy(
            update={
                "metadata": {
                    **request.metadata,
                    "exclude_subagent_types": failed_subagents,
                    "fallback_priority": list(dict.fromkeys(fallback_priority)),
                }
            }
        )


__all__ = [
    "CapabilityDynamicPlanner",
    "CapabilityPlanner",
    "CapabilityPlanningError",
]
