import json
from pathlib import Path
from unittest.mock import patch

import pytest

from research_system.common.failures import record_runtime_failure
from research_system.common.jsonl import append_jsonl, read_jsonl
from research_system.runtime import event_store
from research_system.runtime.storage import jsonl


def test_memory_and_runtime_share_storage_and_failure_accounting() -> None:
    assert append_jsonl is jsonl.append_jsonl
    assert read_jsonl is jsonl.read_jsonl
    assert record_runtime_failure is event_store.record_runtime_failure


def test_jsonl_preserves_unicode_and_fails_on_invalid_rows(tmp_path: Path) -> None:
    target = tmp_path / "memory" / "events.jsonl"
    assert read_jsonl(target) == []
    append_jsonl(target, {"text": "记忆", "index": 1})
    assert target.read_bytes() == b'{"text": "\\u8bb0\\u5fc6", "index": 1}\n'
    assert read_jsonl(target) == [{"text": "记忆", "index": 1}]
    with target.open("a", encoding="utf-8") as out:
        out.write("invalid\n")
    with pytest.raises(json.JSONDecodeError):
        read_jsonl(target)


def test_permission_error_remains_visible_after_existing_delays(tmp_path: Path) -> None:
    target = tmp_path / "episodes.jsonl"
    target.touch()
    with (
        patch.object(Path, "open", side_effect=PermissionError("locked")) as opening,
        patch("time.sleep") as delay,
        pytest.raises(PermissionError, match="locked"),
    ):
        read_jsonl(target)
    assert opening.call_count == 5
    assert [call.args[0] for call in delay.call_args_list] == pytest.approx(
        [0.05, 0.1, 0.15, 0.2, 0.25]
    )
