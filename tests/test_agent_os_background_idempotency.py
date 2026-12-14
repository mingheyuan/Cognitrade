"""A reserved background run must not deduplicate its own first execution."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.runtime.agent_os import AgentOS
from research_system.runtime.platform.settings import Settings
from research_system.runtime.storage.jsonl import read_json
from research_system.schemas.protocol import RequestEnvelope


@pytest.fixture
def agent_os(tmp_path):
    settings = Settings.from_env(Path(__file__).resolve().parents[1]).model_copy(
        update={
            "runs_root": tmp_path / "runs",
            "memory_root": tmp_path / "memory",
            "domain_packs_root": tmp_path / "empty_packs",
            "workspace_root": tmp_path / "workspace",
            "codex_enabled": False,
            "openai_base_url": None,
        }
    )
    return AgentOS(settings)


def request():
    return RequestEnvelope(
        user_query="Who are you?",
        constraints={"background": True},
        idempotency_key="background-same-key",
        tenant_id="tenant-one",
        user_id="user-one",
    )


def test_reserved_worker_enters_execution_with_its_own_idempotency_key(agent_os):
    original = request()
    run_id = agent_os.prepare_run(original, run_id="reserved-worker")
    result = agent_os.handle_request(original, run_id=run_id)
    assert result.status == "completed"
    assert result.run_id == run_id
    assert read_json(agent_os.run_store.load_run_paths(run_id).root / "response.json")


def test_external_repeat_does_not_consume_reserved_worker(agent_os):
    original = request()
    run_id = agent_os.prepare_run(original, run_id="reserved-worker")
    repeated = agent_os.handle_request(original.model_copy(update={"request_id": "retry"}))
    assert repeated.status == "running"
    assert repeated.run_id == run_id
    assert agent_os.handle_request(original, run_id=run_id).status == "completed"


def test_api_background_repeated_request_does_not_reserve_another_run(agent_os):
    service = AgentOSRunService(agent_os)
    try:
        with patch.object(service, "_submit_background_worker") as submit:
            first = service.run(request())
            repeat = service.run(request().model_copy(update={"request_id": "retry"}))
        assert first.run_id == repeat.run_id
        assert submit.call_count == 1
        assert len(list(agent_os.settings.runs_root.iterdir())) == 1
    finally:
        service.close()


def test_real_background_worker_finishes_instead_of_returning_its_own_pending_view(agent_os):
    service = AgentOSRunService(agent_os)
    finished = Event()
    responses = []
    original_persist = service._persist_background_response

    def persisted(response):
        responses.append(response)
        original_persist(response)
        finished.set()

    try:
        with patch.object(service, "_persist_background_response", side_effect=persisted):
            accepted = service.run(request())
            assert finished.wait(10), "Background worker did not return"
        assert responses[0].status == "completed"
        assert responses[0].run_id == accepted.run_id
    finally:
        service.close()


def test_service_restart_adopts_and_executes_original_keyed_reservation(agent_os):
    original = request()
    run_id = agent_os.prepare_run(original, run_id="restart-reservation")
    recovered = AgentOSRunService(AgentOS(agent_os.settings))
    recovered.close()  # Joins the actual recovery worker, not a sleep-based poll.
    result = read_json(agent_os.run_store.load_run_paths(run_id).root / "response.json")
    assert result and result["status"] == "completed"
    assert result["run_id"] == run_id
    assert len(list(agent_os.settings.runs_root.iterdir())) == 1


def test_two_concurrent_posts_reserve_once_and_completed_replay_stays_idempotent(agent_os):
    service = AgentOSRunService(agent_os)
    try:
        with (
            patch.object(service, "_submit_background_worker") as submit,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first, second = list(executor.map(lambda _: service.run(request()), range(2)))
        assert first.run_id == second.run_id
        assert submit.call_count == 1
        original = RequestEnvelope.model_validate(read_json(
            agent_os.run_store.load_run_paths(first.run_id).request
        ))
        complete = agent_os.handle_request(original, run_id=first.run_id)
        repeat = service.run(request())
        assert repeat.model_dump() == complete.model_dump()
        assert len(list(agent_os.settings.runs_root.iterdir())) == 1
    finally:
        service.close()


def test_same_key_from_another_user_does_not_replay_private_run(agent_os):
    service = AgentOSRunService(agent_os)
    try:
        with patch.object(service, "_submit_background_worker"):
            first = service.run(request())
            second = service.run(request().model_copy(update={"user_id": "user-two"}))
        assert first.run_id != second.run_id
    finally:
        service.close()


def test_explicit_run_id_with_different_request_cannot_start_reservation(agent_os):
    original = request()
    run_id = agent_os.prepare_run(original, run_id="reserved-worker")
    repeat = agent_os.handle_request(original.model_copy(update={"request_id": "different"}), run_id=run_id)
    assert repeat.status == "running"
    assert agent_os.handle_request(original, run_id=run_id).status == "completed"


def test_only_one_owner_can_enter_before_turn_state_is_persisted(agent_os):
    original = request()
    run_id = agent_os.prepare_run(original, run_id="reserved-worker")
    entered, release = Event(), Event()
    handle = agent_os._handle_routed_request

    def delay(**kwargs):
        entered.set()
        assert release.wait(10)
        return handle(**kwargs)

    with (
        patch.object(agent_os, "_handle_routed_request", side_effect=delay) as routed,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        first = executor.submit(agent_os.handle_request, original, run_id=run_id)
        try:
            assert entered.wait(10)
            assert agent_os.handle_request(original, run_id=run_id).status == "running"
            assert routed.call_count == 1
        finally:
            release.set()
        assert first.result(timeout=10).status == "completed"


def test_background_pinned_manifest_fast_validates_without_sync_materialization(agent_os):
    from types import SimpleNamespace
    from research_system.market_data.report_inputs import ReportInputError, ReportInputService

    manifest_hash = "a" * 64
    validate_calls = []
    load_calls = []

    class _Gateway:
        def validate_frozen_report_manifest_reference(self, **kwargs):
            validate_calls.append(kwargs)
            return {
                "manifest_id": kwargs["manifest_id"],
                "manifest_hash": kwargs["manifest_hash"],
                "report_kind": "fund_top_holdings",
                "contract_version": "uzi-3.9.2",
                "status": "frozen",
                "as_of_date": "2026-11-29",
                "items": [
                    {
                        "ordinal": 1,
                        "symbol": "002371.SZ",
                        "market": "CN_A",
                        "bundle_id": "bundle-1",
                        "bundle_manifest_hash": "b" * 64,
                        "weight": 10.0,
                        "context": {},
                    }
                ],
                "validation_mode": "immutable_reference",
            }

        def load_frozen_report_manifest(self, **kwargs):
            load_calls.append(kwargs)
            raise AssertionError("background HTTP intake must not materialize full manifest")

    service = AgentOSRunService(agent_os)
    service.bind_report_inputs(ReportInputService(_Gateway()))
    pinned_request = RequestEnvelope(
        intent="uzi_portfolio_batch",
        user_query="生成组合报告",
        slots={"symbols": ["002371.SZ"], "research_profile": "medium"},
        constraints={
            "background": True,
            "research_profile": "medium",
            "report_manifest_id": "manifest-1",
            "report_manifest_hash": manifest_hash,
        },
        tenant_id="tenant-one",
        user_id="user-one",
    )
    try:
        with patch.object(service, "_submit_background_worker") as submit:
            response = service.run(pinned_request)
        assert response.status == "running"
        assert len(validate_calls) == 1
        assert load_calls == []
        assert submit.call_count == 1
        persisted = read_json(agent_os.run_store.load_run_paths(str(response.run_id)).request)
        assert persisted is not None
        assert persisted["constraints"]["report_manifest_id"] == "manifest-1"
        assert "snapshots" not in persisted["slots"]
    finally:
        service.close()

    class _RevokedGateway:
        def validate_frozen_report_manifest_reference(self, **kwargs):
            raise ReportInputError("bundle_reference_invalid", "冻结 Bundle 已失效")

    revoked_service = AgentOSRunService(agent_os)
    revoked_service.bind_report_inputs(ReportInputService(_RevokedGateway()))
    try:
        with pytest.raises(ReportInputError) as exc_info:
            revoked_service.run(pinned_request)
        assert exc_info.value.code == "bundle_reference_invalid"
    finally:
        revoked_service.close()


def test_compact_persisted_request_strips_heavy_db_manifest_snapshots_only():
    from research_system.runtime.storage.runs.run_store import compact_persisted_request

    manifest_hash = "c" * 64
    heavy_snapshot = {"dimension_id": "12_capital_flow", "facts": {"blob": "x" * 1000}}
    pinned = RequestEnvelope(
        intent="uzi_portfolio_batch",
        user_query="组合报告",
        slots={
            "symbols": ["002371.SZ"],
            "snapshots": [heavy_snapshot],
            "source_refs": [{"type": "market_data_bundle", "id": "b1"}],
            "market_data_bundle": {"kind": "portfolio", "manifest_id": "m1"},
            "report_data_manifest": {
                "manifest_id": "m1",
                "manifest_hash": manifest_hash,
                "as_of_date": "2026-11-29",
                "workflow_pins": {"model_id": "m", "prompt_hash": "p", "workflow_commit": "w"},
                "items": [
                    {
                        "symbol": "002371.SZ",
                        "bundle_id": "b1",
                        "bundle": {"bundle_id": "b1", "as_of_date": "2026-11-29"},
                        "snapshots": [heavy_snapshot],
                        "source_refs": [{"type": "ref"}],
                        "native_quant_auxiliary_recording": {"responses": {"k": "v"}},
                    }
                ],
                "dependencies": [
                    {
                        "dependency_kind": "fund_top_holdings",
                        "symbol": "020464",
                        "snapshots": [heavy_snapshot],
                        "source_refs": [{"type": "ref"}],
                    }
                ],
            },
        },
        constraints={
            "data_source_mode": "bundle_only",
            "report_manifest_id": "m1",
            "report_manifest_hash": manifest_hash,
        },
    )
    compacted = compact_persisted_request(pinned)
    assert "snapshots" not in compacted["slots"]
    assert "source_refs" not in compacted["slots"]
    slim_manifest = compacted["slots"]["report_data_manifest"]
    assert slim_manifest["manifest_id"] == "m1"
    assert slim_manifest["workflow_pins"]["model_id"] == "m"
    assert "snapshots" not in slim_manifest["items"][0]
    assert "native_quant_auxiliary_recording" not in slim_manifest["items"][0]
    assert slim_manifest["items"][0]["bundle"]["bundle_id"] == "b1"
    assert "snapshots" not in slim_manifest["dependencies"][0]

    unpinned = RequestEnvelope(
        intent="stock_check",
        user_query="测试",
        slots={"snapshots": [heavy_snapshot]},
        constraints={"data_source_mode": "bundle_only"},
    )
    assert compact_persisted_request(unpinned)["slots"]["snapshots"] == [heavy_snapshot]


def test_artifact_board_indexed_reads_and_external_append(tmp_path):
    from research_system.runtime.core.artifact_board import ArtifactBoard
    from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord

    board = ArtifactBoard(tmp_path / "artifact_board.jsonl")
    first = board.add(
        ArtifactRecord(
            artifact_id="art-1",
            artifact_type="user_request",
            run_id="run-1",
            request_id="req-1",
            thread_id="thread-1",
            producer=ArtifactProducer(executor="main_agent", capability="intake"),
            content={"中文": "招商中证半导体", "large": "a" * 5000},
        )
    )
    second = board.add(
        ArtifactRecord(
            artifact_id="art-2",
            artifact_type="final_report",
            run_id="run-1",
            request_id="req-1",
            thread_id="thread-1",
            parent_artifact_ids=[first.artifact_id],
            producer=ArtifactProducer(executor="composer", capability="compose"),
            content={"title": "报告结论"},
        )
    )
    raw_text = (tmp_path / "artifact_board.jsonl").read_text(encoding="utf-8")
    assert "招商中证半导体" in raw_text  # UTF-8 without ASCII bloat
    assert [a.artifact_id for a in board.list_artifacts(artifact_type="final_report")] == ["art-2"]
    assert board.get("art-1").content["中文"] == "招商中证半导体"
    assert [a.artifact_id for a in board.lineage("art-2")] == ["art-1"]

    # Supersede via a second ArtifactBoard instance on the same file
    other = ArtifactBoard(tmp_path / "artifact_board.jsonl")
    third = other.add(
        ArtifactRecord(
            artifact_id="art-3",
            artifact_type="final_report",
            run_id="run-1",
            request_id="req-1",
            thread_id="thread-1",
            supersedes_artifact_id="art-2",
            producer=ArtifactProducer(executor="composer", capability="compose"),
            content={"title": "修订报告"},
        )
    )
    assert third.artifact_version == 2
    active = board.list_artifacts(artifact_type="final_report", status="active")
    assert [a.artifact_id for a in active] == ["art-3"]

    # Nested ,"content": inside source_refs must not break fast header scanning
    nested = board.add(
        ArtifactRecord(
            artifact_id="art-4",
            artifact_type="snapshot",
            run_id="run-1",
            request_id="req-1",
            thread_id="thread-1",
            source_refs=[{"type": "evidence", "content": "nested_value", "id": "ev-1"}],
            producer=ArtifactProducer(executor="collector", capability="collect"),
            content={"payload": "z" * 100_000},
        )
    )
    # Large (>1 MiB) source_refs with nested ,"content": must still hit fast-header & cache header_len
    big_refs = [
        {"type": "evidence", "content": f"nested_{i}_" + ("x" * 1024), "id": f"ev-{i}"}
        for i in range(1200)
    ]
    board.add(
        ArtifactRecord(
            artifact_id="art-5",
            artifact_type="stock_snapshot_bundle",
            run_id="run-1",
            request_id="req-1",
            thread_id="thread-1",
            source_refs=big_refs,
            producer=ArtifactProducer(executor="collector", capability="collect"),
            content={"payload": "q" * 200_000},
        )
    )
    from research_system.runtime.core import artifact_board as board_mod
    board_mod._INDEX_CACHE.clear()
    cold_board = ArtifactBoard(tmp_path / "artifact_board.jsonl")
    headers = cold_board.list_artifact_headers(run_id="run-1")
    assert [h.artifact_id for h in headers] == ["art-1", "art-2", "art-3", "art-4", "art-5"]
    idx = cold_board._sync_index()
    assert idx.by_id["art-5"].header_len is not None
    assert idx.by_id["art-5"].header_len > 1024 * 1024
    h4 = cold_board.get_header("art-4")
    assert h4 is not None and h4.content == {} and h4.source_refs[0]["content"] == "nested_value"
    h5 = cold_board.get_header("art-5")
    assert h5 is not None and h5.content == {} and len(h5.source_refs) == 1200
    assert cold_board.count(thread_id=None) == 5
    full4 = cold_board.get("art-4")
    assert full4 is not None and len(full4.content["payload"]) == 100_000


def test_compact_inspect_artifact_and_request_shrink_replay_payload():
    from research_system.runtime.agent_os import AgentOS

    big_snapshot = {
        "artifact_id": "a1",
        "artifact_type": "stock_snapshot_bundle",
        "source_refs": [
            {"type": "news", "id": f"n-{i}", "provider": "akshare", "title": f"T{i}", "content": "X" * 5000}
            for i in range(25)
        ],
        "metadata": {},
    }
    compacted_snap = AgentOS._compact_inspect_artifact(big_snapshot)
    assert len(compacted_snap["source_refs"]) == 10
    assert "content" not in compacted_snap["source_refs"][0]
    assert compacted_snap["source_refs"][0]["title"] == "T0"
    assert compacted_snap["metadata"]["source_ref_total_count"] == 25
    assert compacted_snap["metadata"]["source_refs_compacted"] is True

    final_report = {
        "artifact_id": "a2",
        "artifact_type": "research_report",
        "source_refs": [{"type": "news", "id": "n-1", "content": "keep me"}],
        "metadata": {},
    }
    assert AgentOS._compact_inspect_artifact(final_report) == final_report

    heavy_req = {
        "request": {
            "user_query": "分析 020464",
            "intent": "uzi_portfolio_batch",
            "slots": {
                "report_data_manifest": {
                    "manifest_id": "m1",
                    "manifest_hash": "h1",
                    "items": [
                        {"ordinal": 1, "symbol": "688256.SH", "context": {"huge": "y" * 50000}, "bundle": {"items": [1, 2]}}
                    ],
                    "input_preflight": [{"symbol": "688256.SH", "details": "z" * 20000}],
                },
                "market_data_bundle": {
                    "bundles": [{"bundle_id": "b1", "symbol": "688256.SH", "items": [{"d": 1}, {"d": 2}]}]
                },
            },
        }
    }
    compacted_req = AgentOS._compact_inspect_request(heavy_req)
    m = compacted_req["request"]["slots"]["report_data_manifest"]
    assert m["manifest_id"] == "m1"
    assert "context" not in m["items"][0] and "bundle" not in m["items"][0]
    assert m["items"][0]["symbol"] == "688256.SH"
    assert m["input_preflight"] == {"compacted": True, "item_count": 1}
    b0 = compacted_req["request"]["slots"]["market_data_bundle"]["bundles"][0]
    assert "items" not in b0 and b0["item_count"] == 2
