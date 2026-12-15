import pytest

from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.planning.capability_planner import (
    CapabilityPlanner,
    CapabilityPlanningError,
)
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
    outputs = ("source", "research_report", "evidence", "chart", "summary")
    manifest = DomainPackManifest(
        domain_id="sample",
        version="1",
        description="Output priorities",
        artifact_types=[
            ArtifactTypeDefinition(artifact_type=key) for key in ("input", *outputs)
        ],
        capabilities=[
            CapabilityDefinition(
                subagent_type="writer",
                capability="sample.write",
                consumes=[ArtifactPort(artifact_type="input")],
                produces=[ArtifactPort(artifact_type=key) for key in outputs],
            )
        ],
        quality_gates=[
            QualityGateDefinition(
                gate_id="review_report", artifact_type="research_report"
            )
        ],
        planner_policies={
            "profile_intents": ["review"],
            "profile_output_intents": ["review"],
            "intent_outputs": {"review": ["research_report", "evidence", "source"]},
            "default_profile": "brief",
            "profile_outputs": {"brief": ["chart", "evidence"]},
            "method_catalog": {
                "abstract": {
                    "capability": "sample.write",
                    "output_artifact_types": ["summary", "evidence"],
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


def review(inputs: dict[str, object]) -> CapabilityPlanningRequest:
    return CapabilityPlanningRequest(
        domain_id="sample",
        objective="Review",
        available_artifact_types=["input"],
        required_artifact_types=["source", "source"],
        metadata={"intent": "review", "intent_inputs": inputs},
    )


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ({}, ["source", "research_report", "evidence", "chart"]),
        (
            {"requested_methods": [" ABSTRACT ", "abstract"]},
            ["source", "evidence", "summary"],
        ),
        (
            {
                "methodologies": "abstract",
                "research_deliverables": [" source ", "chart", "chart"],
            },
            ["source", "research_report", "evidence", "chart"],
        ),
        (
            {"requested_methods": "abstract", "required_artifact_types": "evidence"},
            ["source", "research_report", "evidence"],
        ),
        ({"required_artifact_types": [" "]}, ["source", "research_report", "evidence"]),
    ],
)
def test_intent_output_order_and_report_gate(
    planner: CapabilityPlanner, inputs: dict[str, object], expected: list[str]
) -> None:
    request = review(inputs)
    for graph in [planner.build_lazy_graph(request), planner.build_graph(request)]:
        assert graph.metadata["required_artifact_types"] == expected
        assert graph.governance.required_gate_ids == (
            ["review_report"] if "research_report" in expected else []
        )
    assert request.required_artifact_types == ["source", "source"]


def test_explicit_deliverable_does_not_suppress_invalid_methods(
    planner: CapabilityPlanner,
) -> None:
    query = review(
        {
            "required_artifact_types": "summary",
            "requested_methods": ["bad", " BAD ", "absent"],
        }
    )
    for build in (planner.build_lazy_graph, planner.build_graph):
        with pytest.raises(
            CapabilityPlanningError,
            match=r"^unknown Pack method contract\(s\): absent, bad$",
        ):
            build(query)
