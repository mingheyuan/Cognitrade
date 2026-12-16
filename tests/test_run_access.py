"""Owner checks for historical and current Agent OS runs."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.runtime import write_json


@pytest.mark.parametrize(
    ("user", "tenant", "allowed"),
    [
        ("api_token", "api_token", True),
        ("api_token", None, False),
        ("user", "api_token", False),
        (None, None, True),
    ],
)
def test_legacy_owner_scope(
    tmp_path: Path, user: str | None, tenant: str | None, allowed: bool
) -> None:
    runs = object.__new__(AgentOSRunService)
    agent = Mock()
    runs.agent_os = agent
    request = tmp_path / "request.json"
    write_json(request, {"user_id": None, "tenant_id": ""})
    agent.run_store.load_run_paths.return_value.request = request
    assert runs._run_matches_scope("old", user_id=user, tenant_id=tenant) is allowed


def test_absent_and_out_of_scope_runs_share_the_same_error(tmp_path: Path) -> None:
    runs = object.__new__(AgentOSRunService)
    agent = Mock()
    runs.agent_os = agent
    request = tmp_path / "request.json"
    write_json(request, {"user_id": "owner", "tenant_id": "org"})
    agent.run_store.load_run_paths.return_value.request = request
    with pytest.raises(FileNotFoundError) as other:
        runs.detail("run", user_id="other", tenant_id="org")
    agent.run_store.load_run_paths.side_effect = FileNotFoundError("no directory")
    with pytest.raises(FileNotFoundError) as missing:
        runs.detail("run", user_id="owner", tenant_id="org")
    assert other.value.args == missing.value.args == ("run not found: run",)
    agent.inspect_run.assert_not_called()


def test_missing_request_keeps_run_identifier(tmp_path: Path) -> None:
    runs = object.__new__(AgentOSRunService)
    agent = Mock()
    runs.agent_os = agent
    agent.run_store.load_run_paths.return_value.root = tmp_path
    with pytest.raises(ValueError, match="missing request payload: unfinished"):
        runs._request_envelope("unfinished")
