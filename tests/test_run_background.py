"""Startup ownership and lease release at background worker boundaries."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.runtime import Settings, read_json, write_json
from research_system.schemas import RequestEnvelope


@pytest.mark.parametrize("has_snapshots", [False, True])
def test_compact_and_full_reservations_recover_only_after_binding(
    tmp_path: Path, has_snapshots: bool
) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    request = {
        "user_query": "offline",
        "constraints": {
            "data_source_mode": "bundle_only",
            "report_manifest_id": "id",
            "report_manifest_hash": "digest",
        },
        "slots": {"snapshots": [{"id": "snapshot"}] if has_snapshots else []},
    }
    for name in ("child", "report"):
        write_json(tmp_path / name / "agent_os_pending.json", {})
    write_json(
        tmp_path / "child" / "request.json",
        {"user_query": "child", "constraints": {"fund_holding_report_child": True}},
    )
    write_json(tmp_path / "report" / "request.json", request)
    service = AgentOSRunService(agent)
    try:
        agent.adopt_prepared_run.assert_not_called()
        with patch.object(service, "_submit_background_worker") as submit:
            service.bind_report_inputs(Mock(spec=["freeze_request"]))
        agent.adopt_prepared_run.assert_called_once_with("report")
        submit.assert_called_once()
        run_id, recovered = submit.call_args.args
        assert run_id == "report"
        assert recovered.constraints["report_manifest_id"] == "id"
        assert recovered.constraints["report_manifest_hash"] == "digest"
        assert ("data_source_mode" in recovered.constraints) is has_snapshots
        assert read_json(tmp_path / "report" / "request.json") == request
    finally:
        service.close()


def test_worker_failure_releases_lease_after_recording_failure(tmp_path: Path) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    agent.run_store.load_run_paths.return_value.root = tmp_path
    agent.inspect_run.side_effect = ValueError("stale snapshot")
    service = AgentOSRunService(agent)
    try:
        assert service._claim_background_lease("r")
        request = RequestEnvelope(user_query="offline", request_id="request")
        assert service._run_background("r", request) is None
        assert read_json(tmp_path / "run_state.json") == {
            "run_id": "r",
            "request_id": "request",
            "status": "failed",
            "error": "ValueError: stale snapshot",
        }
        assert not (tmp_path / "agent_os_worker_lease.json").exists()
    finally:
        service.close()


def test_release_does_not_remove_another_owners_lease(tmp_path: Path) -> None:
    agent = Mock()
    agent.settings = Settings.model_construct(runs_root=tmp_path)
    agent.run_store.load_run_paths.return_value.root = tmp_path
    service = AgentOSRunService(agent)
    try:
        lease = tmp_path / "agent_os_worker_lease.json"
        write_json(lease, {"worker_id": "other"})
        service._release_background_lease("r")
        assert read_json(lease) == {"worker_id": "other"}
    finally:
        service.close()
