from pathlib import Path
from unittest.mock import call, patch

import pytest

from research_system.common import json_files
from research_system.runtime.storage import jsonl


def test_runtime_and_leases_share_file_codec(tmp_path: Path) -> None:
    assert jsonl.read_json is json_files.read_json
    assert jsonl.write_json is json_files.write_json
    assert jsonl.write_json_array is json_files.write_json_array
    path = tmp_path / "leases" / "entry.json"
    assert jsonl.read_json(path) is None
    json_files.write_json(path, {"标签": "收盘"}, compact=True)
    assert path.read_bytes() == '{"标签":"收盘"}\n'.encode()
    assert jsonl.read_json(path) == {"标签": "收盘"}
    jsonl.write_json_array(path, ({"n": n} for n in range(3)))
    assert json_files.read_json(path) == [{"n": 0}, {"n": 1}, {"n": 2}]


def test_invalid_json_is_observable_and_redacted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "stale.json"
    path.write_text('{"owner":"private-value"', encoding="utf-8")
    assert json_files.read_json(path) is None
    assert "storage.read_json.decode failed type=JSONDecodeError count=" in caplog.text
    assert "private-value" not in caplog.text


def test_permission_denied_preserves_last_error_and_waits(tmp_path: Path) -> None:
    path = tmp_path / "occupied.json"
    path.touch()
    errors = [PermissionError(str(i)) for i in range(5)]
    with (
        patch.object(Path, "open", side_effect=errors),
        patch("research_system.common.json_files.time.sleep") as pause,
        pytest.raises(PermissionError) as caught,
    ):
        json_files.read_json(path)
    assert caught.value is errors[-1]
    assert pause.call_args_list == [call(0.05 * i) for i in range(1, 6)]
