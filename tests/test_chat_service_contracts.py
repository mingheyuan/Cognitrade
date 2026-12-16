from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.chat_service import ChatService
from research_system.api.chat_store import ChatThreadStore
from research_system.api.errors import ApiError
from research_system.runtime import Settings
from research_system.schemas import ProgressState, RequestEnvelope, ResponseEnvelope


def make_response(status: str) -> ResponseEnvelope:
    return ResponseEnvelope.model_validate(
        {
            "request_id": "req",
            "run_id": "job",
            "status": status,
            "message": "detail",
            "progress": ProgressState(status_message="progress", percent=40),
            "result": {"final_artifact_ids": ["a", "b"]},
            "artifacts": [{"content": {"conclusion": " conclusion "}}],
        }
    )


@pytest.fixture
def chat(tmp_path: Path) -> tuple[ChatThreadStore, ChatService]:
    settings = Mock(spec=Settings, memory_root=tmp_path)
    return ChatThreadStore(settings), ChatService(settings)


def test_resume_pending_clarification_with_prior_context(
    chat: tuple[ChatThreadStore, ChatService],
) -> None:
    store, service = chat
    tid = service.create_thread()["thread_id"]
    runs = Mock()
    runs.run.side_effect = [
        make_response("needs_clarification"),
        make_response("completed"),
    ]
    req = RequestEnvelope(
        user_query="detail", conversation_context=[{"extra": "input"}]
    )
    service.submit_research(tid, req, run_service=runs)
    service.submit_research(tid, req, run_service=runs)
    first, second = runs.run.call_args_list
    assert first.kwargs == {}
    assert second.kwargs == {"run_id": "job"}
    actual = second.args[0]
    assert actual.conversation_context[0]["open_question"] == "conclusion"
    assert actual.conversation_context[-1] == {"extra": "input"}
    assert req.conversation_context == [{"extra": "input"}]
    row = store.read_all_turns(thread_id=tid)[-1]
    assert row["metadata"] == {
        "status": "completed",
        "clarification_pending": False,
        "final_artifact_ids": ["a", "b"],
    }


def test_background_completion_matches_the_last_assistant_for_this_run(
    chat: tuple[ChatThreadStore, ChatService],
) -> None:
    store, service = chat
    tid = service.create_thread()["thread_id"]
    service.record_run_completion(thread_id=tid, response=make_response("running"))
    assert store.read_all_turns(thread_id=tid) == []
    response = make_response("completed")
    service.record_run_completion(thread_id=tid, response=response)
    store.append_turn(
        thread_id=tid,
        role="assistant",
        run_id="other",
        turn_type="research_result",
        content="other",
    )
    service.record_run_completion(thread_id=tid, response=response)
    assert [r["content"] for r in store.read_all_turns(thread_id=tid)] == [
        "conclusion",
        "other",
    ]


def test_legacy_unowned_threads_are_restricted_to_token_identity(
    chat: tuple[ChatThreadStore, ChatService],
) -> None:
    store, service = chat
    tid = store.ensure_thread("legacy")
    assert service.list_threads(user_id="alice", tenant_id="org") == []
    with pytest.raises(ApiError) as exc:
        service.get_thread(tid, user_id="alice", tenant_id="org")
    assert exc.value.code == "chat_thread_not_found"
    assert (
        service.get_thread(tid, user_id="api_token", tenant_id="api_token")["thread_id"]
        == tid
    )
