"""Tool contract parsing, ownership and registration conflicts."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.vendors.mcp_source_registry import (
    McpServerSource,
    McpSourceRegistry,
    McpToolDefinition,
)
from research_system.runtime.core.tool_registry import (
    CoreToolContext,
    CoreToolRegistry,
    register_domain_pack_tools,
    register_mcp_tools,
    run_status,
)
from research_system.schemas.tools import ToolDefinition


def _context(root: Path) -> CoreToolContext:
    return CoreToolContext(
        run_id="r", thread_id="t", request_id="q", run_root=root, actor="subagent:test"
    )


def _sources() -> McpSourceRegistry:
    return McpSourceRegistry(
        servers=[
            McpServerSource(
                id=name,
                name=name,
                transport="stdio",
                command="offline",
                tools=(McpToolDefinition(name="read"), McpToolDefinition(name="list")),
            )
            for name in ("first", "second")
        ]
    )


def test_source_and_name_are_bound_for_each_registered_tool(tmp_path: Path) -> None:
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    sources = _sources()
    provided = [{"type": "file", "id": "original"}]
    with patch(
        "research_system.runtime.core.mcp_tool_adapter.invoke_mcp_tool",
        return_value={"source_refs": provided},
    ) as invoke:
        register_mcp_tools(registry, source_registry=sources)
        for server in sources.list_all():
            for tool in server.tools:
                result = registry.invoke(
                    tool_name=f"mcp.{server.id}.{tool.name}",
                    arguments={},
                    context=_context(tmp_path),
                )
                assert result.status == "completed"
                assert invoke.call_args.kwargs["server_source"] is server
                assert invoke.call_args.kwargs["tool_name"] == tool.name
                assert result.source_refs == [
                    {"type": "file", "id": "original"},
                    {
                        "type": "mcp_tool",
                        "server_id": server.id,
                        "tool_name": tool.name,
                    },
                ]
    assert provided == [{"type": "file", "id": "original"}]


def test_conflict_precedes_pack_resolution_and_preserves_first_registration(
    tmp_path: Path,
) -> None:
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    registry.register(
        ToolDefinition(name="occupied", description="original"), lambda a, _c: a
    )
    extensions = Mock()
    extensions.list.return_value = [Mock(domain_id="pack")]
    extensions.tool_definitions.return_value = [
        ToolDefinition(
            name="occupied", description="duplicate", implementation="tools:other"
        )
    ]
    with pytest.raises(ValueError, match="duplicate Tool Registry name: occupied"):
        register_domain_pack_tools(registry, extensions)
    extensions.resolve_callable.assert_not_called()
    assert registry.definition("occupied").description == "original"


def test_mcp_conflict_preserves_the_registered_descriptors(tmp_path: Path) -> None:
    registry = CoreToolRegistry(resource_lease_root=tmp_path / "leases")
    sources = _sources()
    register_mcp_tools(registry, source_registry=sources)
    before = registry.definitions()
    with pytest.raises(
        ValueError, match=r"duplicate MCP Tool Registry name: mcp\.first\.read"
    ):
        register_mcp_tools(registry, source_registry=sources)
    assert registry.definitions() == before


def test_explicit_empty_current_state_beats_legacy_state(tmp_path: Path) -> None:
    context = _context(tmp_path)
    assert run_status({}, context) == {"run_id": "r", "status": "running"}
    (tmp_path / "run_state.json").write_text('{"status":"paused"}', encoding="utf-8")
    assert run_status({}, context) == {"status": "paused"}
    current = tmp_path / "main_agent_state.json"
    current.write_text("{}", encoding="utf-8")
    assert run_status({}, context) == {}
    current.write_text(json.dumps([["status", "completed"]]), encoding="utf-8")
    assert run_status({}, context) == {"status": "completed"}
