from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.chat_store import ChatThreadStore
from research_system.runtime import Settings, append_jsonl, write_json


@pytest.fixture
def store(tmp_path: Path) -> ChatThreadStore:
    return ChatThreadStore(Mock(spec=Settings, memory_root=tmp_path))


def test_compaction_preserves_archived_order_and_context_limits(
    store: ChatThreadStore,
) -> None:
    tid = store.create_thread()
    for index in range(17):
        store.append_turn(
            thread_id=tid,
            role="user",
            content=f"question {index}",
            turn_type="research_query",
            run_id=f"r{index}",
        )
        if index in (3, 10, 16):
            store.compact_thread(tid)
    assert [
        row["turn_seq"] for row in store.read_archived_turns(thread_id=tid)
    ] == list(range(1, 10))
    assert [row["turn_seq"] for row in store.read_all_turns(thread_id=tid)] == list(
        range(10, 18)
    )
    assert store.thread_detail(tid)["lifetime_turn_count"] == 17
    contexts = store.build_context(tid)
    assert [item["type"] for item in contexts] == [
        "chat_thread_profile",
        *["chat_thread_summary"] * 2,
        *["chat_thread_turn"] * 6,
    ]
    assert [row["covered_turn_count"] for row in contexts[1:3]] == [11, 17]
    assert [row["content"] for row in contexts[3:]] == [
        f"question {i}" for i in range(11, 17)
    ]


def test_fork_preserves_identity_and_copies_the_session(store: ChatThreadStore) -> None:
    parent = store.create_thread(user_id="u", tenant_id="t")
    store.append_turn(
        thread_id=parent,
        role="assistant",
        content="answer",
        turn_type="research_result",
        metadata={"follow_up": "next"},
    )
    store.write_thread_checkpoint(
        thread_id=parent, session_state={"thread_id": parent, "stage": "complete"}
    )
    store.compact_thread(parent)
    store.archive_thread(parent)
    child = store.fork_thread(parent)
    assert store.load_thread_checkpoint(thread_id=child) == {
        "thread_id": child,
        "session_state": {"thread_id": child, "stage": "complete"},
    }
    metadata = store.load_thread_metadata(thread_id=child)
    assert metadata is not None
    assert [
        metadata[k]
        for k in (
            "user_id",
            "tenant_id",
            "parent_thread_id",
            "archived",
            "fork_turn_count",
        )
    ] == ["u", "t", parent, False, 1]
    assert [row["thread_id"] for row in store.list_threads(scope="archived")] == [
        parent
    ]
    assert [row["thread_id"] for row in store.list_threads()] == [child]
    assert store.build_context(child)[0]["last_result_follow_up"] == "next"


def test_empty_checkpoint_and_legacy_history(store: ChatThreadStore) -> None:
    tid = store.create_thread()
    write_json(
        store.summaries_root / f"{tid}.json",
        {"summary_text": "legacy", "covered_turn_count": "2"},
    )
    assert store.preview_thread(tid, turn_limit=0)["summary_turn_count"] == 2
    store.write_thread_checkpoint(thread_id=tid, session_state={})
    assert store.thread_detail(tid)["has_checkpoint"] is True
    append_jsonl(
        store.summary_history_root / f"{tid}.jsonl",
        {"summary_text": "new", "metadata": None},
    )
    assert store.preview_thread(tid, turn_limit=0)["summary_text"] == "new"
    assert store.build_context(tid)[0]["metadata"] == {}


def test_clarification_metadata_controls_open_questions(store: ChatThreadStore) -> None:
    tid = store.create_thread()
    store.append_turn(
        thread_id=tid,
        role="assistant",
        content="clarify?",
        turn_type="research_result",
        metadata={"clarification_pending": True},
    )
    assert store.build_context(tid)[0]["open_question"] == "clarify?"
    store.append_turn(
        thread_id=tid,
        role="assistant",
        content="done",
        turn_type="research_result",
        metadata={"summary": "ready"},
    )
    profile = store.build_context(tid)[0]
    assert profile["open_question"] is None
    assert profile["last_result_summary"] == "ready"
