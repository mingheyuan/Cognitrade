"""Exercise AgentOS state transitions without model or provider requests."""

from pathlib import Path

import pytest

from research_system.runtime.agent_os import AgentOS
from research_system.runtime.platform.settings import Settings
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.schemas.core_runtime import RequestIntakeDecision
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
)
from research_system.schemas.protocol import RequestEnvelope


@pytest.fixture
def runtime(tmp_path: Path) -> AgentOS:
    repo = Path(__file__).resolve().parents[1]
    settings = Settings.from_env(repo).model_copy(
        update={
            "domain_packs_root": repo / "domain_packs",
            "runs_root": tmp_path / "runs",
            "memory_root": tmp_path / "memory",
            "codex_enabled": False,
            "openai_base_url": None,
        }
    )
    return AgentOS(settings)


@pytest.fixture
def reserved(runtime: AgentOS) -> RequestEnvelope:
    request = RequestEnvelope(
        thread_id="thread", user_query="比较", slots={"symbols": ["600000"]}
    )
    runtime.prepare_run(request, run_id="r")
    return request


def test_reloading_catalog_waits_for_reserved_work(
    runtime: AgentOS, reserved: RequestEnvelope
) -> None:
    old = runtime.list_domain_packs()
    with pytest.raises(RuntimeError, match="prepared"):
        runtime.reload_domain_packs()
    assert runtime.list_domain_packs() == old
    assert runtime.inspect_run("r")["mode"] == "pending"
    assert runtime._claim_prepared_start(reserved, "r", "r")
    assert not runtime._claim_prepared_start(reserved, "r", "r")


def test_clarification_thread_is_preserved_across_answer(
    runtime: AgentOS, reserved: RequestEnvelope
) -> None:
    events: list[str] = []
    decision = RequestIntakeDecision(
        status="needs_clarification",
        request_kind="domain_task",
        recommended_mode="graph",
        clarification_question="比较期间",
        missing_fields=["period"],
    )
    response = runtime._create_clarification_run(
        request=reserved,
        decision=decision,
        run_id="r",
        event_callback=lambda row: events.append(row["event_type"]),
    )
    assert response.status == "needs_clarification"
    ans = RequestEnvelope(
        user_query="2025", thread_id="elsewhere", slots={"period": "2025"}
    )
    with pytest.raises(ValueError, match="different thread"):
        runtime._merge_pending_clarification(ans, run_id="r")
    assert runtime._is_pending_clarification("r")
    updated = runtime._merge_pending_clarification(
        ans.model_copy(update={"thread_id": "thread"}), run_id="r"
    )
    assert updated.request_id == reserved.request_id
    assert updated.slots == {"symbols": ["600000"], "period": "2025"}
    assert updated.conversation_context[-1]["answer"] == "2025"
    runtime._complete_clarification_run(
        run_id="r",
        request=updated,
        event_callback=lambda row: events.append(row["event_type"]),
    )
    assert events == ["clarification_requested", "clarification_resolved"]
    assert not runtime._is_pending_clarification("r")


def test_pre_turn_cancellation_survives_pause(
    runtime: AgentOS, reserved: RequestEnvelope
) -> None:
    assert runtime.cancel("r")
    assert runtime.pause("r")
    root = runtime.run_store.load_run_paths("r").root
    assert read_json(root / "execution_control.json") == {
        "pause_requested": False,
        "cancel_requested": True,
    }


def test_graph_response_belongs_to_root_turn(
    runtime: AgentOS, reserved: RequestEnvelope
) -> None:
    root = runtime.run_store.load_run_paths("r").root
    graph = ExecutionGraph(domain_id="finance_ashare", objective="比较")
    snapshot = ExecutionRunSnapshot(
        run_id="r",
        thread_id="plan",
        request_id=reserved.request_id,
        graph=graph,
        status="completed",
    )
    write_json(root / "execution_snapshot.json", snapshot.model_dump(mode="json"))
    write_json(
        root / "turn_state.json",
        {"turn_id": "t", "thread_id": "thread", "status": "completed"},
    )
    write_json(root / "task_state.json", {"continuation": {"stage": "recorded"}})
    response = runtime._response_from_graph(
        reserved, ExecutionRunResult(snapshot=snapshot)
    )
    assert (response.turn_id, response.thread_id) == ("t", "thread")
    assert response.continuation == {"stage": "recorded"}
    assert response.status == "completed"
    assert runtime.inspect_run("r")["snapshot"]["thread_id"] == "plan"


def test_inspection_keeps_current_recovery_and_zero_price() -> None:
    raw = {
        "dimensions": {
            "0_basic": {"data": {"code": "X", "price": 0, "raw": "omit"}},
            "2_kline": {},
        }
    }
    item = {"raw": raw, "recovery_history": [1, 2, 3, 4, 5]}
    content = {"results": [item], "recovery_history": list(range(8))}
    compacted = AgentOS._compact_uzi_native_analysis_content(content)
    result = compacted["results"][0]
    assert result["raw"]["dimension_count"] == 2
    assert result["raw"]["dimensions"] == {
        "0_basic": {"data": {"code": "X", "price": 0}}
    }
    assert result["recovery_history"] == [{"omitted_earlier_entries": 2}, 3, 4, 5]
    assert compacted["recovery_history"] == [
        {"omitted_earlier_entries": 3},
        3,
        4,
        5,
        6,
        7,
    ]
    assert "2_kline" in raw["dimensions"]
