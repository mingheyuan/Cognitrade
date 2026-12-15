"""Declared Core context fields for tool workspaces and lease owners."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.configuration import Settings, build_settings_kwargs
from research_system.runtime.core.tool_registry import (
    CoreToolContext,
    CoreToolRegistry,
    read_file,
    search_files,
)
from research_system.schemas.tools import ToolDefinition


@pytest.mark.parametrize(
    ("worker", "expected"), [(None, "run-1"), ("worker-a", "worker-a")]
)
def test_lease_owner_follows_the_invoking_context(
    tmp_path: Path,
    worker: str | None,
    expected: str,
) -> None:
    store = Mock()
    store.acquire.return_value = None
    registry = CoreToolRegistry(resource_lease_store=store)
    handler = Mock()
    registry.register(
        ToolDefinition(
            name="local", description="fixture", resource_key_fields=["run_id"]
        ),
        handler,
    )
    context = CoreToolContext(
        run_id="run-1",
        thread_id="thread",
        request_id="request",
        run_root=tmp_path,
        actor="main_agent",
        worker_id=worker,
    )
    result = registry.invoke(tool_name="local", arguments={}, context=context)
    assert result.status == "rejected"
    assert result.retryable
    assert store.acquire.call_args.kwargs["metadata"]["worker_id"] == expected
    handler.assert_not_called()


@pytest.mark.parametrize("configured", [True, False])
def test_relative_file_tools_share_the_selected_root(
    tmp_path: Path, configured: bool
) -> None:
    settings = Settings.model_validate(build_settings_kwargs(tmp_path, {}))
    run = tmp_path / "run"
    run.mkdir()
    settings.workspace_root.mkdir()
    (run / "note.txt").write_text("run", encoding="utf-8")
    (settings.workspace_root / "note.txt").write_text("workspace", encoding="utf-8")
    context = CoreToolContext(
        run_id="run-1",
        thread_id="thread",
        request_id="request",
        run_root=run,
        actor="main_agent",
        settings=settings if configured else None,
    )
    expected = "workspace" if configured else "run"
    target = settings.workspace_root if configured else run
    assert read_file({"path": "note.txt"}, context)["content"] == expected
    assert search_files({"path": "note.txt", "query": expected}, context)[
        "matches"
    ] == [{"path": str((target / "note.txt").resolve()), "line": 1, "text": expected}]
    assert read_file({"path": str(run / "note.txt")}, context)["content"] == "run"
