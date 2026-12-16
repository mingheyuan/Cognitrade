"""Contracts for application objects and independently supplied tool inputs."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from research_system.adapters.storage.resource_lease import (
    FileResourceLeaseStore,
    build_resource_lease_store,
)
from research_system.adapters.vendors.mcp_source_registry import McpSourceRegistry
from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.api.dependencies import ApiPrincipal
from research_system.api.route_support import (
    identity_scope_kwargs,
    research_validation_capabilities,
)
from research_system.configuration import Settings, build_settings_kwargs
from research_system.runtime import AgentOS
from research_system.runtime.hooks import HookRuntime, LifecycleInput


def test_explicit_lease_root_wins_over_application_configuration(tmp_path: Path) -> None:
    settings = Settings.model_validate(build_settings_kwargs(tmp_path, {}))
    explicit = tmp_path / "tool"
    store = build_resource_lease_store(settings=settings, resource_lease_root=explicit)
    assert isinstance(store, FileResourceLeaseStore)
    assert store.root == explicit
    assert build_resource_lease_store(settings=SimpleNamespace()) is None


def test_standalone_server_file_precedes_configured_path(tmp_path: Path) -> None:
    settings = Settings.model_validate(build_settings_kwargs(tmp_path, {}))
    source = tmp_path / "custom.yaml"
    source.write_text("servers:\n  - id: tools\n    command: offline\n", encoding="utf-8")
    server = McpSourceRegistry(settings, config_path=source).get("tools")
    assert server is not None
    assert server.command == "offline"
    assert McpSourceRegistry(SimpleNamespace()).get("tools") is None


def test_authenticated_scope_requires_an_opted_in_service() -> None:
    principal = ApiPrincipal(actor_id="a", authenticated=True, user_id="u", tenant_id="t")
    service = object.__new__(AgentOSRunService)
    assert identity_scope_kwargs(service, principal) == {"user_id": "u", "tenant_id": "t"}
    assert identity_scope_kwargs(service, None) == {}
    assert identity_scope_kwargs(SimpleNamespace(), principal) == {}


def test_builtin_catalog_calls_follow_declaration_order() -> None:
    events: list[str] = []

    def record(name: str) -> list[str]:
        events.append(name)
        return [name]

    runs = object.__new__(AgentOSRunService)
    runs.agent_os = object.__new__(AgentOS)
    with (
        patch.object(AgentOS, "supported_intents", side_effect=lambda: record("intents")),
        patch.object(AgentOS, "supported_methods", side_effect=lambda: record("methods")),
        patch.object(AgentOS, "supported_snapshot_types", side_effect=lambda: record("snapshot_types")),
    ):
        result = research_validation_capabilities(runs)
    assert events == ["intents", "methods", "snapshot_types"]
    assert result == {f"supported_{name}": [name] for name in events}


def test_external_catalog_can_be_partially_bound_after_startup() -> None:
    service = SimpleNamespace(agent_os=SimpleNamespace())
    assert research_validation_capabilities(service)["supported_methods"] is None
    service.agent_os.supported_methods = lambda: ("one", "two")
    assert research_validation_capabilities(service) == {
        "supported_intents": None,
        "supported_methods": ["one", "two"],
        "supported_snapshot_types": None,
    }


def test_generic_hook_dict_cannot_supply_envelope_identifiers() -> None:
    events: list[tuple[object, object, object]] = []
    runtime = HookRuntime(emitter=lambda _, row: events.append((row["run_id"], row["thread_id"], row["turn_id"])))
    runtime.register("TurnStart", lambda _: None)
    runtime.run_lifecycle(LifecycleInput(
        event="TurnStart", run_id="run", thread_id="thread", turn_id="turn", task_type="regular",
    ))
    runtime.run_event("TurnStart", {"run_id": "key", "thread_id": "key", "turn_id": "key"})
    assert events == [("run", "thread", "turn")] * 2 + [(None, None, None)] * 2
