"""Parsing the historical shapes used by API readers and runtime configuration."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.agent_os_dashboard_service import AgentOSDashboardService
from research_system.api.chat_service import ChatService
from research_system.api.config import ApiConfig
from research_system.api.holding_batch_store import HoldingBatchStore
from research_system.api.run_access import RunAccess
from research_system.api.run_background import parse_pending_owner
from research_system.api.run_history import RunHistory
from research_system.runtime import read_json, write_json
from research_system.schemas import ProgressState, ResponseEnvelope


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("{", "must be valid JSON"),
        ("{}", "must be a JSON list"),
        ("[null]", "entries must be objects"),
        ('[{"roles": 1}]', "roles must be a list"),
    ],
)
def test_principal_configuration_reports_the_offending_level(
    tmp_path: Path, raw: str, reason: str,
) -> None:
    with patch("research_system.api.config.load_settings_env_values", return_value={
        "COGNITRADE_API_PRINCIPALS": raw,
    }), pytest.raises(ValueError) as caught:
        ApiConfig.from_env(tmp_path)
    assert str(caught.value) == f"COGNITRADE_API_PRINCIPALS {reason}"


@pytest.mark.parametrize(
    ("record", "dashboard", "run", "holding"),
    [
        ([], True, False, False),
        ({}, True, True, False),
        ({"user_id": "api_token", "tenant_id": "api_token"}, True, True, True),
        ({"user_id": "api_token", "tenant_id": "other"}, False, False, False),
    ],
)
def test_readers_retain_their_own_legacy_scope_rules(
    tmp_path: Path, record: object, dashboard: bool, run: bool, holding: bool,
) -> None:
    path = tmp_path / "request.json"
    write_json(path, record)
    agent = Mock()
    agent.run_store.load_run_paths.return_value.request = path
    runs = RunAccess()
    runs.agent_os = agent
    store = HoldingBatchStore(Mock(), agent, read_json)
    scope = {"user_id": "api_token", "tenant_id": "api_token"}
    assert AgentOSDashboardService._run_matches_scope(tmp_path, **scope) is dashboard
    assert runs._run_matches_scope("r", **scope) is run
    assert store._matches_scope(tmp_path, **scope) is holding


def test_resource_error_names_the_invalid_entry() -> None:
    agent = Mock()
    agent.registry.get.return_value.metadata = {
        "dashboard_views": {"v": {"resources": {"risk": [1]}}},
    }
    with pytest.raises(ValueError) as caught:
        AgentOSDashboardService(agent).view(domain_id="fund", view_id="v")
    assert str(caught.value) == "dashboard resource must be an object: fund:v:risk"


def test_empty_manifest_remains_distinct_from_unreadable_input() -> None:
    store = HoldingBatchStore(Mock(), Mock(), read_json)
    inline: dict[str, object] = {}
    assert store._manifest_for_state({"_report_data_manifest": inline}) is inline
    assert store._manifest_for_state({"_report_data_manifest": []}) is None


def test_pending_owner_prefers_child_report_over_manifest() -> None:
    slots = {"report_data_manifest": {"id": "snapshot"}}
    assert parse_pending_owner({"constraints": [], "slots": slots}) == "report"
    child = {"fund_holding_report_child": True, "data_source_mode": "bundle_only"}
    assert parse_pending_owner({"constraints": child, "slots": slots}) == "holdings"


def test_summary_and_history_keep_their_opposite_search_orders() -> None:
    response = ResponseEnvelope(
        request_id="req", status="completed", message="direct",
        progress=ProgressState(status_message="done", percent=100),
        artifacts=[
            {"artifact_type": "research_report", "content": {"conclusion": "first"}},
            {"artifact_type": "research_report", "content": ["partial"]},
            {"artifact_type": "research_report", "content": {"conclusion": "last"}},
        ],
    )
    assert ChatService._result_summary(response) == "first"
    history = RunHistory()
    detail = {"artifacts": [*response.artifacts, None]}
    assert history._parse_history_message("run", detail) == "last"
