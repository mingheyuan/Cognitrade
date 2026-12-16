"""Offline graph lifecycle tests with the repository's deterministic contract example."""

from pathlib import Path
from typing import Any

import pytest

from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.execution.core.graph_runner import (
    ExecutionGraphRunner,
    GraphExecutionError,
)
from research_system.runtime.planning.capability_planner import CapabilityPlanner
from research_system.runtime.storage.jsonl import read_jsonl, write_json
from research_system.schemas.artifacts import ArtifactDraft
from research_system.schemas.domain_pack import CapabilityPlanningRequest
from research_system.schemas.execution_graph import ExecutionGraph


@pytest.fixture
def registry() -> DomainPackRegistry:
    return DomainPackRegistry.load(Path(__file__).resolve().parents[1] / "domain_packs")


@pytest.fixture
def graph(registry: DomainPackRegistry) -> ExecutionGraph:
    graph = CapabilityPlanner(registry).build_graph(
        CapabilityPlanningRequest(
            domain_id="legal_contract",
            objective="Review obligations",
            available_artifact_types=["contract_document"],
            required_artifact_types=["legal_review_report"],
        )
    )
    graph.governance.max_concurrency = 1
    return graph


def document() -> ArtifactDraft:
    return ArtifactDraft(
        artifact_type="contract_document",
        content={
            "text": "Supplier shall deliver monthly. Customer may terminate for breach."
        },
        source_refs=[{"type": "contract", "id": "local"}],
    )


def test_step_yields_only_with_more_work(
    tmp_path: Path, registry: DomainPackRegistry, graph: ExecutionGraph
) -> None:
    runner = ExecutionGraphRunner(registry=registry, run_root=tmp_path)
    step = runner.step(
        graph=graph,
        run_id="r",
        thread_id="t",
        request_id="q",
        seed_artifacts=[document()],
    )
    assert step.safe_point and step.should_continue
    paused = runner.replay()
    assert paused.status == "paused"
    done_before = {
        key for key, value in paused.node_states.items() if value.status == "completed"
    }
    assert done_before
    finished = runner.resume()
    assert finished.snapshot.status == "completed"
    for key in done_before:
        assert (
            finished.snapshot.node_states[key].output_artifact_ids
            == paused.node_states[key].output_artifact_ids
        )


def test_explicit_pause_and_cancel_do_not_auto_advance(
    tmp_path: Path, registry: DomainPackRegistry, graph: ExecutionGraph
) -> None:
    runner = ExecutionGraphRunner(registry=registry, run_root=tmp_path)
    write_json(
        runner.control_path, {"pause_requested": True, "cancel_requested": False}
    )
    step = runner.step(
        graph=graph,
        run_id="r",
        thread_id="t",
        request_id="q",
        seed_artifacts=[document()],
    )
    assert step.result.snapshot.status == "paused"
    assert not step.should_continue
    write_json(runner.control_path, {"pause_requested": True, "cancel_requested": True})
    again = runner.step(
        graph=graph, run_id="r", thread_id="t", request_id="q", resume=True
    )
    assert not again.should_continue
    assert again.result.snapshot.status == "cancelled"


def test_replay_checks_the_committed_file(
    tmp_path: Path, registry: DomainPackRegistry, graph: ExecutionGraph
) -> None:
    runner = ExecutionGraphRunner(registry=registry, run_root=tmp_path)
    result = runner.run(
        graph=graph,
        run_id="r",
        thread_id="t",
        request_id="q",
        seed_artifacts=[document()],
    )
    assert result.snapshot.status == "completed"
    receipts = [
        row
        for row in read_jsonl(runner.events_path)
        if row["event_type"] == "graph_snapshot_persisted"
    ]
    write_json(tmp_path / str(receipts[-1]["snapshot_ref"]), {"run_id": "changed"})
    with pytest.raises(GraphExecutionError, match="receipt hash mismatch"):
        runner.replay()


def test_retry_commits_only_the_successful_attempt(
    tmp_path: Path, registry: DomainPackRegistry, graph: ExecutionGraph
) -> None:
    node = next(n for n in graph.nodes if n.node_id == "legal_clause_extractor")
    node.max_attempts = 2
    events: list[dict[str, Any]] = []
    runner = ExecutionGraphRunner(
        registry=registry,
        run_root=tmp_path,
        event_callback=events.append,
        failure_injections=[
            {
                "kind": "capability",
                "target": node.capability,
                "count": 1,
                "reason": "transient",
            }
        ],
    )
    result = runner.run(
        graph=graph,
        run_id="r",
        thread_id="t",
        request_id="q",
        seed_artifacts=[document()],
    )
    assert result.snapshot.status == "completed"
    assert result.snapshot.node_states[node.node_id].attempt_count == 2
    actions = [e["event_type"] for e in events if e.get("node_id") == node.node_id]
    assert actions.count("graph_node_attempt_failed") == 1
    assert actions.count("artifact_committed") == 1
    assert (
        actions.index("graph_node_attempt_failed")
        < actions.index("artifact_committed")
        < actions.index("graph_node_completed")
    )


def test_reusing_checkpoint_rejects_other_request_before_writes(
    tmp_path: Path, registry: DomainPackRegistry, graph: ExecutionGraph
) -> None:
    runner = ExecutionGraphRunner(registry=registry, run_root=tmp_path)
    runner.step(
        graph=graph,
        run_id="r",
        thread_id="t",
        request_id="q",
        seed_artifacts=[document()],
    )
    previous = runner.snapshot_path.read_bytes()
    with pytest.raises(GraphExecutionError, match="resume identity"):
        runner.run(
            graph=graph, run_id="r", thread_id="t", request_id="other", resume=True
        )
    assert runner.snapshot_path.read_bytes() == previous
