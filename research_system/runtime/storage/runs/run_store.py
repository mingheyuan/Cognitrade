from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.presentation.display import build_display_summary
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.schemas.protocol import RequestEnvelope
from research_system.schemas.runtime import RunStateSnapshot

_COMPACT_MANIFEST_ITEM_DROP_KEYS = frozenset(
    {"snapshots", "source_refs", "native_quant_auxiliary_recording"}
)
_COMPACT_DEPENDENCY_DROP_KEYS = frozenset({"snapshots", "source_refs"})


def _compact_manifest_for_persistence(manifest: Mapping[str, Any]) -> dict[str, Any]:
    slim = dict(manifest)
    raw_items = manifest.get("items")
    if isinstance(raw_items, list):
        slim["items"] = [
            {
                key: value
                for key, value in item.items()
                if key not in _COMPACT_MANIFEST_ITEM_DROP_KEYS
            }
            if isinstance(item, Mapping)
            else item
            for item in raw_items
        ]
    raw_deps = manifest.get("dependencies")
    if isinstance(raw_deps, list):
        slim["dependencies"] = [
            {
                key: value
                for key, value in dep.items()
                if key not in _COMPACT_DEPENDENCY_DROP_KEYS
            }
            if isinstance(dep, Mapping)
            else dep
            for dep in raw_deps
        ]
    return slim


def compact_persisted_request(
    request: RequestEnvelope,
    *,
    preserve_child_bundle_snapshots: bool = False,
) -> dict[str, Any]:
    """Serialize a RequestEnvelope without duplicating heavy DB-backed snapshots.

    When a request is pinned to an immutable DB report manifest
    (``report_manifest_id`` + ``report_manifest_hash``), the full materialized
    snapshots live in the database and in the run's ``ArtifactBoard``.
    Omitting them before ``model_dump`` avoids walking/copying hundreds of
    megabytes of snapshots and keeps ``request.json`` / ``agent_os_request.json``
    small (kilobytes instead of hundreds of megabytes).
    """
    constraints = request.constraints
    slots = request.slots
    if not isinstance(constraints, Mapping) or not isinstance(slots, Mapping):
        return request.model_dump(mode="json")
    if (
        preserve_child_bundle_snapshots
        and constraints.get("fund_holding_report_child") is True
    ):
        return request.model_dump(mode="json")
    manifest_id = str(constraints.get("report_manifest_id") or "").strip()
    manifest_hash = str(constraints.get("report_manifest_hash") or "").strip()
    if not (manifest_id and manifest_hash):
        return request.model_dump(mode="json")

    has_heavy_slot = (
        bool(slots.get("snapshots"))
        or bool(slots.get("source_refs"))
        or isinstance(slots.get("report_data_manifest"), Mapping)
        or (
            isinstance(slots.get("user_request"), Mapping)
            and any(
                key in slots["user_request"]
                for key in ("snapshots", "source_refs", "report_data_manifest")
            )
        )
    )
    if not has_heavy_slot:
        return request.model_dump(mode="json")

    compacted_slots = dict(slots)
    compacted_slots.pop("snapshots", None)
    compacted_slots.pop("source_refs", None)
    if isinstance(compacted_slots.get("report_data_manifest"), Mapping):
        compacted_slots["report_data_manifest"] = _compact_manifest_for_persistence(
            compacted_slots["report_data_manifest"]
        )
    if isinstance(compacted_slots.get("user_request"), Mapping):
        user_req = dict(compacted_slots["user_request"])
        user_req.pop("snapshots", None)
        user_req.pop("source_refs", None)
        if isinstance(user_req.get("report_data_manifest"), Mapping):
            user_req["report_data_manifest"] = _compact_manifest_for_persistence(
                user_req["report_data_manifest"]
            )
        compacted_slots["user_request"] = user_req
    compacted = request.model_copy(update={"slots": compacted_slots}, deep=False)
    return compacted.model_dump(mode="json")


class RunPaths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.request = root / "request.json"
        self.run_state = root / "run_state.json"
        self.turn_state = root / "turn_state.json"
        self.artifact_board = root / "artifact_board.jsonl"


class RunStore:
    def __init__(self, runs_root: Path) -> None:
        self.runs_root = runs_root
        self.runs_root.mkdir(parents=True, exist_ok=True)

    def create_run(
        self,
        request: RequestEnvelope,
        intent: str,
        *,
        run_id: str | None = None,
        reuse_existing: bool = False,
    ) -> tuple[str, RunPaths, RunStateSnapshot]:
        run_id = str(run_id or "").strip() or generate_ulid()
        root = self.runs_root / run_id
        if root.exists():
            if reuse_existing:
                paths = RunPaths(root)
                existing_request = read_json(paths.request)
                if not isinstance(existing_request, dict) or existing_request.get("request_id") != request.request_id:
                    raise FileExistsError(f"run already exists with a different request: {run_id}")
                existing_state = read_json(paths.run_state)
                if isinstance(existing_state, dict):
                    return run_id, paths, RunStateSnapshot.model_validate(existing_state)
            raise FileExistsError(f"run already exists: {run_id}")
        paths = RunPaths(root)
        paths.root.mkdir(parents=True, exist_ok=True)
        write_json(
            paths.request,
            compact_persisted_request(request, preserve_child_bundle_snapshots=True),
        )
        snapshot = RunStateSnapshot(
            run_id=run_id,
            request_id=request.request_id,
            intent=intent,
            status="received",
        )
        write_json(paths.run_state, snapshot.model_dump(mode="json"))
        return run_id, paths, snapshot

    def list_runs(self) -> list[dict]:
        rows: list[dict] = []
        for run_dir in sorted(self.runs_root.iterdir(), reverse=True):
            if not run_dir.is_dir():
                continue
            summary_payload = read_json(run_dir / "summary.json")
            result_payload = read_json(run_dir / "result.json")
            run_state_payload = read_json(run_dir / "run_state.json")
            payload = self._select_history_payload(summary_payload=summary_payload, run_state_payload=run_state_payload)
            if payload is None:
                payload = {
                    "status": "unknown",
                    "message": "运行元数据不可用",
                }
            payload["run_id"] = run_dir.name
            display_summary = build_display_summary(
                result_payload=result_payload,
                summary_payload=summary_payload or payload,
            )
            if display_summary:
                payload["display_summary"] = display_summary
            payload["child_thread_count"] = self._child_thread_count(run_dir)
            rows.append(payload)
        return rows

    def _select_history_payload(self, *, summary_payload: dict | None, run_state_payload: dict | None) -> dict | None:
        if self._is_transient_cancel_summary(summary_payload, run_state_payload):
            return run_state_payload
        return summary_payload or run_state_payload

    def _is_transient_cancel_summary(self, summary_payload: dict | None, run_state_payload: dict | None) -> bool:
        if not isinstance(summary_payload, dict) or not isinstance(run_state_payload, dict):
            return False
        if summary_payload.get("message") != "Cancellation requested.":
            return False
        if summary_payload.get("status") != "cancelled":
            return False
        return str(run_state_payload.get("status") or "") != "cancelled"

    def load_run_paths(self, run_id: str) -> RunPaths:
        root = self.runs_root / run_id
        if not root.exists():
            raise FileNotFoundError(f"run not found: {run_id}")
        return RunPaths(root)

    def find_run_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> str | None:
        key = str(idempotency_key or "").strip()
        if not key:
            return None
        for run_dir in sorted(self.runs_root.iterdir(), reverse=True):
            if not run_dir.is_dir():
                continue
            payload = read_json(run_dir / "request.json")
            if not isinstance(payload, dict) or payload.get("idempotency_key") != key:
                continue
            if tenant_id is not None and payload.get("tenant_id") != tenant_id:
                continue
            if user_id is not None and payload.get("user_id") != user_id:
                continue
            return run_dir.name
        return None

    def _child_thread_count(self, run_dir: Path) -> int:
        threads_root = run_dir / "threads"
        if not threads_root.exists():
            return 0
        return len(list(threads_root.glob("*.thread.json")))


__all__ = ["RunPaths", "RunStore"]
