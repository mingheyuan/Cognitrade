from copy import deepcopy

import pytest

from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.planning.capability_planner import CapabilityPlanner
from research_system.schemas.domain_pack import (
    ArtifactTypeDefinition,
    CapabilityDefinition,
    CapabilityPlanningRequest,
    DomainPackManifest,
    QualityGateDefinition,
)
from research_system.schemas.execution_graph import ArtifactPort


@pytest.fixture
def planner() -> CapabilityPlanner:
    manifest = DomainPackManifest(
        domain_id="sample",
        version="1.0.0",
        description="Profile choice fixture",
        artifact_types=[
            ArtifactTypeDefinition(artifact_type=key) for key in ("input", "report")
        ],
        capabilities=[
            CapabilityDefinition(
                subagent_type="reader",
                capability="sample.read",
                consumes=[ArtifactPort(artifact_type="input")],
                produces=[ArtifactPort(artifact_type="report")],
            )
        ],
        quality_gates=[
            QualityGateDefinition(gate_id="quality", artifact_type="report")
        ],
        planner_policies={
            "profile_intents": ["review"],
            "profile_output_intents": ["review"],
            "intent_profiles": {"review": "focused"},
            "default_profile": "fallback",
            "research_profiles": {
                "focused": {
                    "methods": ["summary"],
                    "token_budget": 83,
                    "max_duration_seconds": 17,
                },
                "broad": {"deadline_policy": "unbounded", "max_duration_seconds": 2},
            },
            "method_catalog": {
                "summary": {
                    "capability": "sample.read",
                    "output_artifact_types": ["report"],
                    "required_gate_ids": ["quality"],
                    "required_inputs": [
                        {
                            "artifact_type": "input",
                            "required_fields": [
                                {
                                    "path": "data",
                                    "type": "any",
                                    "source_required": False,
                                }
                            ],
                        }
                    ],
                }
            },
        },
    )
    return CapabilityPlanner(DomainPackRegistry([manifest]))


def plan_request(inputs: dict[str, object]) -> CapabilityPlanningRequest:
    return CapabilityPlanningRequest(
        domain_id="sample",
        objective="Review",
        available_artifact_types=["input"],
        required_artifact_types=["report"],
        metadata={"intent": "review", "intent_inputs": inputs},
        token_budget=91,
        cost_budget=0.0,
    )


@pytest.mark.parametrize(
    ("raw", "lazy_profile"), [(None, "focused"), ("", "focused"), ("   ", None)]
)
def test_profile_default_selection_and_limit_order(
    planner: CapabilityPlanner, raw: str | None, lazy_profile: str | None
) -> None:
    query = plan_request({"research_profile": raw})
    original = deepcopy(query)
    root = planner.build_lazy_graph(query)
    graph = planner.build_graph(query)
    assert root.metadata["selected_research_profile"] == lazy_profile
    assert graph.metadata["selected_research_profile"] == "focused"
    assert root.governance.token_budget == 91
    assert graph.governance.token_budget == 83
    assert graph.governance.timeout_seconds == 17
    assert root.governance.cost_budget == graph.governance.cost_budget == 0
    assert (
        root.governance.required_gate_ids
        == graph.governance.required_gate_ids
        == ["quality"]
    )
    assert query == original


def test_method_whitespace_is_removed_at_each_planning_stage(
    planner: CapabilityPlanner,
) -> None:
    query = plan_request({"requested_methods": [" "]})
    assert planner.build_lazy_graph(query).metadata["selected_method_ids"] == []
    assert planner.build_graph(query).metadata["selected_method_ids"] == ["summary"]


def test_explicit_unbounded_profile_and_normalized_method(
    planner: CapabilityPlanner,
) -> None:
    query = plan_request({"research_profile": " BROAD ", "methodologies": " SuMmaRy "})
    for graph in [planner.build_lazy_graph(query), planner.build_graph(query)]:
        assert graph.metadata["requested_research_profile"] == "broad"
        assert graph.metadata["profile_selection_reason"] == "user_explicit_profile"
        assert graph.metadata["selected_method_ids"] == ["summary"]
        assert graph.governance.timeout_seconds is None
