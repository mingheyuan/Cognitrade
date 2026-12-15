from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from .config.settings_env import load_settings_env_values
from .core.id_utils import generate_ulid
from .core.time_utils import parse_utc_datetime
from .event_store import configure_telemetry, record_runtime_failure, shutdown_telemetry
from .platform.checks import run_checks
from .platform.settings import Settings, ensure_workspace_layout
from .presentation.display import (
    localize_public_error_fields,
    localize_runtime_error,
    localize_runtime_event,
    runtime_status_message,
)
from .storage.jsonl import append_jsonl, read_json, read_jsonl, write_json
from .veighna import VeighNaRuntime

if TYPE_CHECKING:
    from . import (
        agent_os,
        config,
        core,
        diagnostics,
        domain_packs,
        execution,
        planning,
        platform,
        presentation,
        providers,
        storage,
        workspace,
    )
    from .agent_os import AgentOS
    from .core.approvals import HumanApprovalStore, approval_policy_fingerprint
    from .core.artifact_board import ArtifactBoard
    from .core.tool_registry import CoreToolError
    from .diagnostics.doctoring.doctor import build_status, run_doctor
    from .domain_packs.finance import finance
    from .domain_packs.providers import FundMaster, SecurityMaster, SnapshotCollector
    from .storage.runs.retention import RunRetentionService

__all__ = [
    "AgentOS",
    "ArtifactBoard",
    "CoreToolError",
    "FundMaster",
    "HumanApprovalStore",
    "RunRetentionService",
    "SecurityMaster",
    "Settings",
    "SnapshotCollector",
    "VeighNaRuntime",
    "agent_os",
    "append_jsonl",
    "approval_policy_fingerprint",
    "build_status",
    "config",
    "configure_telemetry",
    "core",
    "diagnostics",
    "domain_packs",
    "ensure_workspace_layout",
    "execution",
    "finance",
    "generate_ulid",
    "load_settings_env_values",
    "localize_public_error_fields",
    "localize_runtime_error",
    "localize_runtime_event",
    "parse_utc_datetime",
    "planning",
    "platform",
    "presentation",
    "providers",
    "read_json",
    "read_jsonl",
    "record_runtime_failure",
    "run_checks",
    "run_doctor",
    "runtime_status_message",
    "shutdown_telemetry",
    "storage",
    "workspace",
    "write_json",
]

_EXPORTS = {
    "agent_os": "research_system.runtime.agent_os",
    "config": "research_system.runtime.config",
    "core": "research_system.runtime.core",
    "diagnostics": "research_system.runtime.diagnostics",
    "domain_packs": "research_system.runtime.domain_packs",
    "execution": "research_system.runtime.execution",
    "planning": "research_system.runtime.planning",
    "platform": "research_system.runtime.platform",
    "presentation": "research_system.runtime.presentation",
    "providers": "research_system.runtime.providers",
    "storage": "research_system.runtime.storage",
    "workspace": "research_system.runtime.workspace",
}


def __getattr__(name: str) -> object:
    # Agent services depend on schemas that also import runtime primitives.
    if name == "finance":
        from .domain_packs.finance import finance

        return finance
    if name in {"FundMaster", "SecurityMaster", "SnapshotCollector"}:
        from .domain_packs.providers import (
            FundMaster,
            SecurityMaster,
            SnapshotCollector,
        )

        return {
            "FundMaster": FundMaster,
            "SecurityMaster": SecurityMaster,
            "SnapshotCollector": SnapshotCollector,
        }[name]
    if name == "AgentOS":
        from .agent_os import AgentOS

        return AgentOS
    if name == "HumanApprovalStore":
        from .core.approvals import HumanApprovalStore

        return HumanApprovalStore
    if name == "approval_policy_fingerprint":
        from .core.approvals import approval_policy_fingerprint

        return approval_policy_fingerprint
    if name == "ArtifactBoard":
        from .core.artifact_board import ArtifactBoard

        return ArtifactBoard
    if name == "CoreToolError":
        from .core.tool_registry import CoreToolError

        return CoreToolError
    if name == "build_status":
        from .diagnostics.doctoring.doctor import build_status

        return build_status
    if name == "run_doctor":
        from .diagnostics.doctoring.doctor import run_doctor

        return run_doctor
    if name == "RunRetentionService":
        from .storage.runs.retention import RunRetentionService

        return RunRetentionService
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = import_module(module_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
