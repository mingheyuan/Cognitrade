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
)
from research_system.schemas.execution_graph import ArtifactPort


def make_planner() -> CapabilityPlanner:
    manifest = DomainPackManifest(
        domain_id="sample",
        version="1",
        description="Dependency test",
        artifact_types=[
            ArtifactTypeDefinition(artifact_type=k)
            for k in ("raw", "rows", "counts", "report")
        ],
        capabilities=[
            CapabilityDefinition(
                subagent_type="data.load",
                capability="sample.load",
                consumes=[
                    ArtifactPort(
                        artifact_type="raw", selector={"dimensions": ["events"]}
                    )
                ],
                produces=[
                    ArtifactPort(artifact_type="rows"),
                    ArtifactPort(artifact_type="counts"),
                ],
                max_retries=0,
            ),
            CapabilityDefinition(
                subagent_type="data-load",
                capability="sample.report",
                consumes=[
                    ArtifactPort(artifact_type="rows"),
                    ArtifactPort(artifact_type="counts", required=False),
                ],
                produces=[ArtifactPort(artifact_type="report")],
            ),
            CapabilityDefinition(
                subagent_type="loop",
                capability="sample.loop",
                consumes=[ArtifactPort(artifact_type="report")],
                produces=[ArtifactPort(artifact_type="raw")],
            ),
        ],
    )
    return CapabilityPlanner(DomainPackRegistry([manifest]))


def request_for(available: list[str], outputs: list[str]) -> CapabilityPlanningRequest:
    return CapabilityPlanningRequest(
        domain_id="sample",
        objective="Summarize",
        available_artifact_types=available,
        required_artifact_types=outputs,
        available_artifact_refs=[
            {"artifact_type": "raw", "artifact_id": "other", "snapshot_type": "price"},
            {"artifact_type": "raw", "artifact_id": "match", "snapshot_type": "events"},
        ],
    )


def test_resolution_order_and_repeated_dependency() -> None:
    graph = make_planner().build_graph(request_for(["raw"], ["report", "counts"]))
    assert [node.node_id for node in graph.nodes] == [
        "domain_task",
        "data_load",
        "data_load_2",
    ]
    _, load, report = graph.nodes
    assert load.max_attempts == 1
    assert load.input_artifact_ids == ["match"]
    assert report.depends_on == ["data_load"]
    assert [port.selector["producer_node_id"] for port in report.consumes] == [
        "data_load",
        "data_load",
    ]
    assert all(port.required for port in report.consumes)
    assert [
        item["artifact_type"] for item in graph.metadata["capability_selections"]
    ] == ["report", "rows"]


def test_cycle_failure_does_not_leak_selection_into_later_graph() -> None:
    planner = make_planner()
    with pytest.raises(
        CapabilityPlanningError, match=r"^capability artifact cycle: report$"
    ):
        planner.build_graph(request_for([], ["report"]))
    first = planner.build_graph(request_for(["raw"], ["report", "counts"]))
    second = planner.build_graph(request_for(["rows"], ["report"]))
    assert len(first.nodes) == 3
    assert len(second.nodes) == 2
    output = second.nodes[-1]
    assert not output.depends_on
    assert not output.consumes[1].required
    assert "producer_node_id" not in output.consumes[1].selector


def test_already_available_output_does_not_require_a_producer() -> None:
    graph = make_planner().build_graph(request_for(["report"], ["report"]))
    assert [node.node_id for node in graph.nodes] == ["domain_task"]
    assert graph.metadata["capability_selections"] == []
