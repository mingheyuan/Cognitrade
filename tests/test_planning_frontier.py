from copy import deepcopy

import pytest

from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.planning.capability_planner import (
    CapabilityDynamicPlanner,
    CapabilityPlanner,
    CapabilityPlanningError,
)
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.domain_pack import (
    ArtifactTypeDefinition,
    CapabilityDefinition,
    CapabilityPlanningRequest,
    DomainPackManifest,
)
from research_system.schemas.execution_graph import ArtifactPort, ExecutionGraph


@pytest.fixture
def plan() -> tuple[CapabilityDynamicPlanner, ExecutionGraph]:
    manifest = DomainPackManifest(
        domain_id="test",
        version="1.0.0",
        description="Frontier choice",
        artifact_types=[
            ArtifactTypeDefinition(artifact_type=name)
            for name in ("evidence", "report")
        ],
        capabilities=[
            CapabilityDefinition(
                capability="sample.read",
                subagent_type="first",
                consumes=[ArtifactPort(artifact_type="evidence")],
                produces=[ArtifactPort(artifact_type="report")],
                fallback_subagent_types=["third"],
            ),
            CapabilityDefinition(
                capability="sample.other",
                subagent_type="second",
                consumes=[ArtifactPort(artifact_type="evidence")],
                produces=[ArtifactPort(artifact_type="report")],
            ),
            CapabilityDefinition(
                capability="sample.backup",
                subagent_type="third",
                consumes=[ArtifactPort(artifact_type="evidence")],
                produces=[ArtifactPort(artifact_type="report")],
            ),
        ],
    )
    planner = CapabilityPlanner(DomainPackRegistry([manifest]))
    request = CapabilityPlanningRequest(
        domain_id="test",
        objective="Review",
        available_artifact_types=["evidence"],
        required_artifact_types=["report"],
    )
    root = planner.build_lazy_graph(request)
    root.revision = 4
    return CapabilityDynamicPlanner(planner), root


def artifact(kind: str, quality: str) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_type=kind,
        run_id="run",
        thread_id="thread",
        request_id="request",
        producer=ArtifactProducer(executor="collector", capability="source"),
        content={"quality_status": quality},
    )


def test_retry_targets_take_priority_and_keep_first_seen_order(
    plan: tuple[CapabilityDynamicPlanner, ExecutionGraph],
) -> None:
    dynamic, graph = plan
    graph.metadata["control_requests"] = [
        {"requested_artifact_types": ["extra"]},
        *(
            {"kind": "request_retry", "target_node_id": name}
            for name in [" task2 ", " ", "task1", "task2"]
        ),
    ]
    original = deepcopy(graph)
    patch = dynamic.evaluate_frontier(graph=graph, frontier=[], artifacts=[])
    assert patch is not None
    assert patch.base_revision == 4
    assert patch.decision_type == "continue"
    assert [(op.op_type, op.target_node_id) for op in patch.operations] == [
        ("rerun_from", "task2"),
        ("rerun_from", "task1"),
    ]
    assert graph == original


def test_replacement_uses_failed_executor_priority_without_reinserting_nodes(
    plan: tuple[CapabilityDynamicPlanner, ExecutionGraph],
) -> None:
    dynamic, graph = plan
    root = graph.nodes[0]
    initial = dynamic.expand_compound(graph=graph, compound=root, artifacts=[])
    first = initial.operations[0].node
    assert first is not None and first.executor == "first"
    graph.nodes.append(first)
    with pytest.raises(CapabilityPlanningError, match="no executable capabilities"):
        dynamic.expand_compound(graph=graph, compound=root, artifacts=[])
    first.status = "failed"
    board = [artifact("evidence", "available")]
    patch = dynamic.evaluate_frontier(graph=graph, frontier=[first], artifacts=board)
    assert patch is not None
    assert patch.decision_type == "replan"
    assert len(patch.operations) == 1
    next_node = patch.operations[0].node
    assert next_node is not None
    assert next_node.parent_node_id == root.node_id
    assert next_node.executor == "third"
    graph.nodes.append(next_node)
    assert (
        dynamic.evaluate_frontier(graph=graph, frontier=[next_node], artifacts=board)
        is None
    )


def test_requested_producer_and_degraded_output_policy(
    plan: tuple[CapabilityDynamicPlanner, ExecutionGraph],
) -> None:
    dynamic, graph = plan
    graph.metadata["control_requests"] = [
        None,
        {"preferred_capabilities": ["sample.other"]},
    ]
    board = [artifact("evidence", "available"), artifact("report", "degraded")]
    patch = dynamic.evaluate_frontier(graph=graph, frontier=[], artifacts=board)
    assert patch is not None
    node = patch.operations[0].node
    assert node is not None and node.executor == "second"
    graph.metadata["allow_degraded_artifacts"] = True
    assert dynamic.evaluate_frontier(graph=graph, frontier=[], artifacts=board) is None


def test_no_candidate_leaves_current_graph_in_place(
    plan: tuple[CapabilityDynamicPlanner, ExecutionGraph],
) -> None:
    dynamic, graph = plan
    graph.metadata["control_requests"] = [{"requested_artifact_types": ["unavailable"]}]
    original = deepcopy(graph)
    assert (
        dynamic.evaluate_frontier(
            graph=graph, frontier=[], artifacts=[artifact("evidence", "available")]
        )
        is None
    )
    assert graph == original
