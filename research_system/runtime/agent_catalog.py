"""Domain catalog, supported request options and guarded registry changes."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from threading import RLock
from typing import Any, cast

from research_system.runtime.core.main_agent import MainAgent, MainAgentPlanRole
from research_system.runtime.core.tool_registry import (
    CoreToolRegistry,
    build_core_tool_registry,
    register_domain_pack_tools,
    register_mcp_tools,
)
from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner
from research_system.runtime.intake.request_intake import RequestIntakeService
from research_system.runtime.planning.capability_planner import (
    CapabilityDynamicPlanner,
    CapabilityPlanner,
)
from research_system.runtime.platform.settings import Settings
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.runtime.storage.jsonl import read_json


def parse_policy_keys(section: object) -> Iterable[object]:
    """Policy declarations use mapping keys for methods and ordered arrays for dimensions."""
    return cast(Iterable[object], section) if section else ()


class AgentCatalog:
    settings: Settings
    registry: DomainPackRegistry
    planner: CapabilityPlanner
    dynamic_planner: CapabilityDynamicPlanner
    plan_agent: MainAgentPlanRole
    provider: CodexProvider
    request_intake: RequestIntakeService
    main_agent: MainAgent
    tool_registry: CoreToolRegistry
    _lock: RLock
    _active: dict[str, ExecutionGraphRunner]
    _prepared_run_ids: set[str]

    def list_domain_packs(self) -> list[dict[str, Any]]:
        return [
            {
                "domain_id": manifest.domain_id,
                "version": manifest.version,
                "payload_sha256": self.registry.pack_digest(manifest.domain_id),
                "integrity": manifest.integrity.model_dump(mode="json"),
                "dependencies": [
                    dependency.model_dump(mode="json")
                    for dependency in manifest.dependencies
                ],
                "description": manifest.description,
                "capabilities": [
                    {
                        "subagent_type": capability.subagent_type,
                        "capability": capability.capability,
                        "consumes": [
                            port.artifact_type for port in capability.consumes
                        ],
                        "produces": [
                            port.artifact_type for port in capability.produces
                        ],
                        "tools": list(capability.tools),
                        "permissions": list(capability.permissions),
                        "parallel_safe": capability.parallel_safe,
                        "failure_mode": capability.failure_mode,
                    }
                    for capability in manifest.capabilities
                ],
                "tools": [
                    tool.model_dump(mode="json")
                    for tool in self.registry.tool_definitions(
                        domain_id=manifest.domain_id
                    )
                ],
                "skills": [
                    skill.model_dump(mode="json")
                    for skill in self.registry.skill_definitions(
                        domain_id=manifest.domain_id
                    )
                ],
                "required_gate_ids": [
                    gate.gate_id for gate in manifest.quality_gates if gate.blocking
                ],
                "method_catalog": dict(
                    manifest.planner_policies.get("method_catalog") or {}
                ),
                "snapshot_dimensions": list(
                    parse_policy_keys(
                        manifest.planner_policies.get("snapshot_dimensions")
                    )
                ),
                "pack_path": str(self.registry.pack_path(manifest.domain_id)),
            }
            for manifest in self.registry.list()
        ]

    def reload_domain_packs(self) -> list[dict[str, Any]]:
        """Refresh the Pack catalog at a safe point between Runs."""

        with self._lock:
            self._assert_pack_reload_safe()
            self._configure_registry(self.registry.reload())
            return self.list_domain_packs()

    def install_domain_pack(
        self, source: Path, *, replace: bool = False
    ) -> dict[str, Any]:
        """Install and activate one local Pack without changing Core Runtime code."""

        with self._lock:
            self._assert_pack_reload_safe()
            manifest = self.registry.install(source, replace=replace)
            self._configure_registry(self.registry)
            return next(
                row
                for row in self.list_domain_packs()
                if row["domain_id"] == manifest.domain_id
            )

    def uninstall_domain_pack(self, domain_id: str) -> dict[str, Any]:
        """Uninstall a Pack only when no Run can still execute it."""

        with self._lock:
            self._assert_pack_reload_safe(domain_id=domain_id)
            manifest = self.registry.uninstall(domain_id)
            self._configure_registry(self.registry)
            return {
                "domain_id": manifest.domain_id,
                "version": manifest.version,
                "status": "uninstalled",
            }

    def _configure_registry(self, registry: DomainPackRegistry) -> None:
        """Rebind all capability-facing services to one registry snapshot."""

        self.registry = registry
        self.planner = CapabilityPlanner(self.registry)
        self.request_intake = RequestIntakeService(
            self.registry, llm_provider=self.provider
        )
        self.tool_registry = register_mcp_tools(
            register_domain_pack_tools(
                build_core_tool_registry(settings=self.settings),
                self.registry,
            ),
            settings=self.settings,
        )
        self.main_agent.tools = self.tool_registry
        self.dynamic_planner = CapabilityDynamicPlanner(self.planner)
        self.plan_agent = MainAgentPlanRole(self.dynamic_planner)

    def _assert_pack_reload_safe(self, *, domain_id: str | None = None) -> None:
        if self._active:
            raise RuntimeError(
                "DomainPack lifecycle changes require no active Agent OS Runs"
            )
        if self._prepared_run_ids:
            raise RuntimeError(
                "DomainPack lifecycle changes require no prepared Agent OS Runs"
            )
        runs_root = self.settings.runs_root
        if not runs_root.exists():
            return
        terminal = {
            "completed",
            "completed_partial",
            "gated",
            "failed",
            "cancelled",
            "timed_out",
        }
        for run_root in runs_root.iterdir():
            if not run_root.is_dir():
                continue
            snapshot = read_json(run_root / "execution_snapshot.json")
            if not isinstance(snapshot, dict) or snapshot.get("status") in terminal:
                continue
            graph = snapshot.get("graph") or {}
            if domain_id is None or graph.get("domain_id") == domain_id:
                raise RuntimeError(
                    "DomainPack lifecycle changes require no non-terminal Run "
                    f"for {graph.get('domain_id') or 'the requested Pack'}"
                )

    def supported_intents(self) -> list[str]:
        """Return Pack-owned intent identifiers for transport validation."""
        return sorted(
            {
                str(intent).strip()
                for manifest in self.registry.list()
                for intent in [
                    *(item.intent_id for item in manifest.intake.intents),
                ]
                if str(intent).strip()
            }
        )

    def supported_methods(self) -> list[str]:
        """Return method identifiers declared by installed Packs."""
        methods: set[str] = set()
        for manifest in self.registry.list():
            policies = manifest.planner_policies
            methods.update(
                str(method).strip().lower()
                for method in parse_policy_keys(policies.get("method_catalog"))
                if str(method).strip()
            )
            methods.update(
                str(method).strip().lower()
                for method in parse_policy_keys(policies.get("methodology_outputs"))
                if str(method).strip()
            )
        return sorted(methods)

    def supported_snapshot_types(self) -> list[str]:
        """Return Pack-owned snapshot dimension identifiers for request validation."""
        dimensions: set[str] = set()
        for manifest in self.registry.list():
            dimensions.update(
                str(item).strip().lower()
                for item in parse_policy_keys(
                    manifest.planner_policies.get("snapshot_dimensions")
                )
                if str(item).strip()
            )
        return sorted(dimensions)
