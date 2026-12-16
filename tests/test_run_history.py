"""Selection of persisted messages and invalidation of run replay entries."""

from pathlib import Path
from unittest.mock import Mock

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.runtime import Settings, write_json


def test_history_isolates_incomplete_runs_and_picks_the_last_report(
    tmp_path: Path,
) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    agent.run_store.list_runs.return_value = [
        {"run_id": key} for key in ("expired", "partial", "report")
    ]
    agent.inspect_run.side_effect = [
        FileNotFoundError("expired"),
        ValueError("invalid"),
        {
            "mode": "pending",
            "snapshot": {"status": "running"},
            "turn": {"child_turns": [{}, {"child_turn_id": "one"}]},
            "task": {"task_type": "review"},
            "artifacts": [
                {
                    "artifact_type": "assistant_message",
                    "content": {"message": "previous"},
                },
                {
                    "artifact_type": "research_report",
                    "content": {"conclusion": " conclusion ", "summary": "summary"},
                },
                {"artifact_type": "assistant_message", "content": None},
            ],
        },
    ]
    service = AgentOSRunService(agent)
    try:
        (row,) = service.history()
        assert row["run_id"] == "report"
        assert row["display_summary"] == "running: conclusion"
        assert row["task_type"] == "review"
        assert row["child_turn_ids"] == ["one"]
    finally:
        service.close()


def test_pending_question_precedes_artifact_and_stored_response(tmp_path: Path) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    agent.run_store.list_runs.return_value = [{"run_id": "needs-info"}]
    agent.run_store.load_run_paths.return_value.root = tmp_path
    write_json(tmp_path / "response.json", {"message": "stored"})
    agent.inspect_run.return_value = {
        "mode": "pending",
        "snapshot": {"clarification_question": " confirm "},
        "artifacts": [
            {"artifact_type": "assistant_message", "content": {"message": "assistant"}}
        ],
    }
    service = AgentOSRunService(agent)
    try:
        (row,) = service.history()
        assert row["message"] == "confirm"
    finally:
        service.close()


def test_replay_is_invalidated_when_the_first_turn_arrives(tmp_path: Path) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    agent.run_store.load_run_paths.return_value.root = tmp_path
    agent.inspect_run.side_effect = [
        {"mode": "pending", "snapshot": {"status": "received"}},
        {"mode": "core", "turn": {"turn_id": "first"}, "artifacts": [{"id": "report"}]},
    ]
    service = AgentOSRunService(agent)
    try:
        first = service.replay("run")
        assert first["mode"] == "pending"
        assert service.replay("run") == first
        agent.inspect_run.assert_called_once_with("run")
        write_json(tmp_path / "turn_state.json", {"turn_id": "first"})
        updated = service.replay("run")
        assert updated["mode"] == "core"
        assert updated["turn"] == {"turn_id": "first"}
        assert agent.inspect_run.call_count == 2
    finally:
        service.close()
