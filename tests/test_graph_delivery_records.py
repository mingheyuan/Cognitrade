from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.runtime.graph_delivery import ensure_graph_assistant_message
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
)


def record(kind: str, key: str, content: dict[str, object]) -> ArtifactRecord:
    return ArtifactRecord(
        run_id="run",
        thread_id="thread",
        request_id="req",
        artifact_type=kind,
        artifact_id=key,
        producer=ArtifactProducer(executor="test", capability="test"),
        content=content,
        confidence=0.7,
        source_refs=[{"type": "fixture", "id": "shared"}],
    )


def graph_result() -> ExecutionRunResult:
    return ExecutionRunResult(
        snapshot=ExecutionRunSnapshot(
            run_id="run",
            thread_id="thread",
            request_id="req",
            graph=ExecutionGraph(domain_id="finance_ashare", objective="复盘"),
            status="completed",
        )
    )


def delivery_host(root: Path, records: list[ArtifactRecord]) -> Mock:
    host = Mock()
    host.settings.llm_request_timeout_seconds = 25
    runner = host._runner.return_value
    runner.run_root = root

    def listed(
        *, run_id: str, status: str, artifact_type: str | None = None
    ) -> list[ArtifactRecord]:
        return [
            item
            for item in records
            if item.run_id == run_id
            and item.status == status
            and (artifact_type is None or item.artifact_type == artifact_type)
        ]

    runner.board.list_artifacts.side_effect = listed
    runner.board.add.side_effect = lambda row: row
    runner.board.add_many.side_effect = lambda rows: rows
    return host


def test_newest_tied_synthesis_wins_over_newer_stale_text(tmp_path: Path) -> None:
    report = record("research_report", "current", {"conclusion": "report"})
    saved = record(
        "main_agent_synthesis",
        "saved",
        {"source_artifact_id": "current", "conclusion": "cached"},
    )
    stale = record(
        "main_agent_synthesis",
        "stale",
        {"source_artifact_ids": ["previous"], "conclusion": "old"},
    )
    reply = record(
        "assistant_message",
        "pack",
        {"message": "old", "source_artifact_ids": ["stale"]},
    )
    host = delivery_host(tmp_path, [report, saved, stale, reply])
    result = ensure_graph_assistant_message(host, graph_result())
    host.main_agent.compose_research_synthesis.assert_not_called()
    runner = host._runner.return_value
    runner.board.add_many.assert_not_called()
    item = runner.board.add.call_args.args[0]
    assert item.content["message"] == "cached"
    assert item.parent_artifact_ids == ["current", "saved"]
    assert item.supersedes_artifact_id == "pack"
    assert item.artifact_version == 2
    assert result.artifact_ids == ["saved", item.artifact_id]


@pytest.mark.parametrize("sources", [["a"], ["a", "b", "stale"]])
def test_method_delivery_supersedes_only_after_collecting_all_sources(
    tmp_path: Path, sources: list[str]
) -> None:
    methods = [record("analysis", key, {"name": key}) for key in ["a", "b"]]
    saved = record(
        "main_agent_synthesis",
        "saved",
        {"source_artifact_ids": sources, "conclusion": "old"},
    )
    host = delivery_host(tmp_path, [*methods, saved])
    host.main_agent.compose_research_synthesis.return_value = {
        "conclusion": "new",
        "assistant_message": "done",
    }
    result = ensure_graph_assistant_message(host, graph_result())
    runner = host._runner.return_value
    runner.board.add.assert_not_called()
    runner.board.add_many.assert_called_once()
    synthesis, assistant = runner.board.add_many.call_args.args[0]
    assert synthesis.supersedes_artifact_id == "saved"
    assert synthesis.source_refs == methods[0].source_refs
    assert synthesis.parent_artifact_ids == ["a", "b"]
    assert assistant.parent_artifact_ids == [synthesis.artifact_id, "a", "b"]
    assert assistant.content["message"] == "done"
    assert result.artifact_ids == [synthesis.artifact_id, assistant.artifact_id]
    assert runner._emit.call_args.kwargs["source_artifact_ids"] == [
        synthesis.artifact_id
    ]


def test_interrupted_delivery_replaces_prior_success(tmp_path: Path) -> None:
    report = record("research_report", "report", {"conclusion": "old"})
    saved = record(
        "main_agent_synthesis",
        "saved",
        {"source_artifact_id": "report", "conclusion": "cached"},
    )
    reply = record(
        "assistant_message",
        "reply",
        {"delivery_status": "completed", "source_artifact_ids": ["saved"]},
    )
    host = delivery_host(tmp_path, [report, saved, reply])
    run = graph_result()
    run.snapshot.status = "paused"
    run.snapshot.clarification_question = "请补充范围"
    result = ensure_graph_assistant_message(host, run)
    host.main_agent.compose_research_synthesis.assert_not_called()
    runner = host._runner.return_value
    item = runner.board.add.call_args.args[0]
    assert item.supersedes_artifact_id == "reply"
    assert item.content["delivery_status"] == "paused"
    assert item.content["message"] == "请补充范围"
    assert item.confidence == 0
    assert item.parent_artifact_ids == ["report"]
    assert result.artifact_ids == [item.artifact_id]
    assert runner._emit.call_args.args[0] == "assistant_message_status"
