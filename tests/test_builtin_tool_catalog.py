"""Public builtin registration, input contracts and per-registry isolation."""

from pathlib import Path

import pytest

from research_system.runtime.core.builtin_tools import register_builtin_tools
from research_system.runtime.core.tool_registry import (
    CoreToolContext,
    CoreToolRegistry,
    build_core_tool_registry,
)


def test_registration_preserves_order_and_ownership(tmp_path: Path) -> None:
    registry = CoreToolRegistry(resource_lease_root=tmp_path)
    register_builtin_tools(registry)
    names = [item.name for item in registry.definitions()]
    assert names == [
        "core.artifact.inspect",
        "core.memory.query",
        "core.request.intake",
        "core.graph.inspect",
        "core.run.status",
        "core.file.read",
        "core.file.search",
        "core.skill.invoke",
        "core.task.clarify",
        "core.followup.task",
        "core.message.compose",
    ]
    followup = registry.definition("core.followup.task")
    assert followup.idempotency_required
    assert followup.allowed_callers == ["main_agent", "system"]
    with pytest.raises(
        ValueError, match=r"duplicate core tool: core\.artifact\.inspect"
    ):
        register_builtin_tools(registry)
    assert [item.name for item in registry.definitions()] == names


def test_each_builtin_registration_owns_its_schemas(tmp_path: Path) -> None:
    first = build_core_tool_registry(resource_lease_root=tmp_path)
    second = build_core_tool_registry(resource_lease_root=tmp_path)
    first.definition("core.memory.query").input_schema["properties"]["limit"][
        "maximum"
    ] = 2
    assert (
        second.definition("core.memory.query").input_schema["properties"]["limit"][
            "maximum"
        ]
        == 100
    )


@pytest.mark.parametrize(
    ("tool", "arguments", "output"),
    [
        (
            "core.task.clarify",
            {"question": " 股票代码？ "},
            {"question": "股票代码？", "missing_fields": []},
        ),
        (
            "core.task.clarify",
            {"question": "", "missing_fields": ["date"]},
            {"question": "", "missing_fields": ["date"]},
        ),
        ("core.message.compose", {"message": " 原样保留 "}, {"message": " 原样保留 "}),
        ("core.message.compose", {"message": 1}, None),
        ("core.task.clarify", {"missing_fields": ["date"]}, None),
        ("core.task.clarify", {"question": "日期", "missing_fields": None}, None),
    ],
)
def test_conversation_arguments_are_validated_before_invoking_tools(
    tmp_path: Path,
    tool: str,
    arguments: dict[str, object],
    output: dict[str, object] | None,
) -> None:
    registry = build_core_tool_registry(resource_lease_root=tmp_path / "leases")
    context = CoreToolContext(
        run_id="run",
        thread_id="thread",
        request_id="request",
        run_root=tmp_path,
        actor="main_agent",
    )
    result = registry.invoke(tool_name=tool, arguments=arguments, context=context)
    if output is None:
        assert result.status == "rejected"
        assert result.error == "Tool 输入 schema 校验失败，请检查参数格式。"
    else:
        assert result.status == "completed"
        assert result.output == output
