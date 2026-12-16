from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from research_system.configuration import Settings
from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.planning.capability_planner import CapabilityPlanner
from research_system.runtime.providers import codex_transport
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord


def make_settings(root: Path) -> Settings:
    paths = (
        "workspace_root",
        "runs_root",
        "reports_root",
        "memory_root",
        "config_root",
        "domain_packs_root",
        "provider_policy_path",
        "data_sources_path",
        "mcp_servers_path",
    )
    return Settings.model_validate(
        {**dict.fromkeys(paths, root), "max_agent_tool_loop_turns": 40}
    )


def test_config_and_native_completion_use_the_declared_runtime(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider = CodexProvider(settings)
    agent = MainAgent(
        settings=settings, run_store=Mock(), memory_store=None, llm_provider=provider
    )
    assert CoreLoopExecutor(agent)._supports_incremental_main_agent()
    assert agent._tool_loop_limit() == 32
    with patch.object(
        provider, "_execute", return_value='{"current":"ready","next":"scan"}'
    ) as request:
        assert agent.observe_graph_progress({"data": "saved"}) == {
            "current": "ready",
            "next": "scan",
        }
        settings.codex_enabled = False
        assert agent.observe_graph_progress({}) is None
        request.assert_called_once()


def test_provider_setting_is_read_at_request_time(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider = CodexProvider(settings)
    ping = AsyncMock(return_value={"ready": True})
    with patch.object(codex_transport, "health", ping):
        assert provider.health() == {"ready": True}
        ping.assert_awaited_once_with(model_provider=settings.codex_model_provider)
        settings.codex_model_provider = "local-example"
        provider.health()
        ping.assert_awaited_with(model_provider="local-example")


def test_external_methods_may_be_bound_after_startup(tmp_path: Path) -> None:
    provider = SimpleNamespace(available=True)
    agent = MainAgent(
        settings=make_settings(tmp_path),
        run_store=Mock(),
        memory_store=None,
        llm_provider=provider,
    )
    with pytest.raises(
        RuntimeError, match="research_synthesis_provider_missing_complete"
    ):
        agent.compose_research_synthesis(request="q", report={}, raise_on_error=True)
    provider.complete = Mock(return_value='{"current":"ok","next":"done"}')
    assert agent.observe_graph_progress({}) == {"current": "ok", "next": "done"}
    provider.complete.assert_called_once()


def test_board_expiry_and_external_degraded_reference() -> None:
    board = ArtifactRecord(
        artifact_id="item",
        artifact_type="stock_snapshot_bundle",
        run_id="run",
        thread_id="t",
        request_id="r",
        producer=ArtifactProducer(executor="fixture", capability="stock"),
        content={"snapshots": [{"quality_status": "available"}]},
        created_at=datetime(2021, 1, 1, tzinfo=UTC),
        metadata={"freshness_ttl_seconds": 1},
    )
    assert CapabilityPlanner.usable_artifact_refs([board]) == []
    board.metadata.clear()
    assert CapabilityPlanner.usable_artifact_types([board]) == {"stock_snapshot_bundle"}
    partial = SimpleNamespace(
        status="active",
        artifact_type="snapshot",
        content={"quality_status": "degraded"},
    )
    external = cast(ArtifactRecord, partial)
    assert CapabilityPlanner.usable_artifact_types([external]) == set()
    assert CapabilityPlanner.usable_artifact_types([external], allow_degraded=True) == {
        "snapshot"
    }
