from __future__ import annotations

from typing import Any

from starlette.concurrency import run_in_threadpool

from research_system.api.dependencies import ApiPrincipal
from research_system.api.errors import ApiError
from research_system.runtime import localize_public_error_fields
from research_system.strategies import StrategyDomainError, owner_scope


async def call_public_service(operation: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a synchronous API service operation and localize its public payload."""
    result = await run_in_threadpool(operation, *args, **kwargs)
    return localize_public_error_fields(result)


async def call_strategy_service(
    operation: Any,
    principal: ApiPrincipal,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run a tenant-scoped strategy operation and translate domain failures."""
    scope = owner_scope(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        actor_id=principal.actor_id,
    )
    try:
        return await run_in_threadpool(operation, scope, *args, **kwargs)
    except StrategyDomainError as exc:
        raise ApiError(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        ) from exc


def identity_scope_kwargs(
    target: Any, principal: ApiPrincipal | None
) -> dict[str, str]:
    service = getattr(target, "__self__", target)
    if principal is None or not principal.authenticated:
        return {}
    from research_system.api.agent_os_admin_service import AgentOSAdminService
    from research_system.api.agent_os_dashboard_service import AgentOSDashboardService
    from research_system.api.agent_os_run_service import AgentOSRunService
    from research_system.api.chat_service import ChatService
    from research_system.api.sse import RunEventSource

    # Injected services opt into owner-scoped calls individually.
    scoped = (
        service.identity_scoped
        if type(service) in (AgentOSAdminService, AgentOSDashboardService, AgentOSRunService, ChatService, RunEventSource)
        else getattr(service, "identity_scoped", False)
    )
    if not scoped:
        return {}
    return {
        "user_id": str(principal.user_id or ""),
        "tenant_id": str(principal.tenant_id or ""),
    }


def research_validation_capabilities(run_service: Any) -> dict[str, list[str] | None]:
    from research_system.api.agent_os_run_service import AgentOSRunService
    from research_system.runtime import AgentOS

    agent_os = run_service.agent_os if type(run_service) is AgentOSRunService else getattr(run_service, "agent_os", None)
    if type(agent_os) is AgentOS:
        return {
            "supported_intents": list(agent_os.supported_intents()),
            "supported_methods": list(agent_os.supported_methods()),
            "supported_snapshot_types": list(agent_os.supported_snapshot_types()),
        }
    # Custom run services need not expose all three validation catalogs.
    capabilities: dict[str, list[str] | None] = {}
    for name in ("intents", "methods", "snapshot_types"):
        resolver = getattr(agent_os, f"supported_{name}", None)
        capabilities[f"supported_{name}"] = (
            list(resolver()) if callable(resolver) else None
        )
    return capabilities


__all__ = [
    "call_public_service",
    "call_strategy_service",
    "identity_scope_kwargs",
    "research_validation_capabilities",
]
