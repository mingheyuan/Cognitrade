"""Snapshot receipts, replay, worker controls and episode persistence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any, cast

from research_system.common.records import parse_optional_record
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.execution.core.execution_context import (
    GraphCancelledError,
    GraphExecutionError,
    GraphTimedOutError,
)
from research_system.runtime.execution.core.graph_events import (
    GraphEvents,
    GraphPaused,
    utc_now,
)
from research_system.runtime.storage.jsonl import read_json, read_jsonl, write_json
from research_system.schemas.execution_graph import (
    ExecutionGraph,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
)


class GraphCheckpoints(GraphEvents):
    def _control(self) -> Mapping[str, object]:
        payload = read_json(self.control_path)
        return cast(Mapping[str, object], payload) if payload else {}

    def replay(self) -> ExecutionRunSnapshot:
        snapshot = self._load_snapshot()
        if snapshot is None:
            raise GraphExecutionError("cannot replay without an execution snapshot")
        events = read_jsonl(self.events_path)
        if not any(
            event.get("event_type") == "graph_snapshot_created" for event in events
        ):
            raise GraphExecutionError("execution event history is incomplete")
        last_persisted = [
            event
            for event in events
            if event.get("event_type") == "graph_snapshot_persisted"
        ]
        if last_persisted:
            snapshot_event = last_persisted[-1]
        else:
            # A process may have crashed after the durable commit-intent event
            # but before the final acknowledgement. The intent payload is a
            # recoverable snapshot receipt, not an untrusted partial state.
            commit_intents = [
                event
                for event in events
                if event.get("event_type") == "graph_snapshot_commit_started"
            ]
            if not commit_intents:
                raise GraphExecutionError(
                    "execution event history has no persisted snapshots"
                )
            snapshot_event = commit_intents[-1]
        replayed = self._snapshot_from_event(snapshot_event)
        if replayed.model_dump(mode="json") != snapshot.model_dump(mode="json"):
            raise GraphExecutionError(
                "execution replay does not match the persisted snapshot"
            )
        return replayed

    def _snapshot_from_event(self, event: dict[str, object]) -> ExecutionRunSnapshot:
        """Load current reference receipts while retaining legacy event replay."""

        legacy = parse_optional_record(event.get("snapshot"))
        if legacy is not None:
            return ExecutionRunSnapshot.model_validate(legacy)
        relative_ref = str(event.get("snapshot_ref") or "").strip()
        expected_hash = str(event.get("snapshot_hash") or "").strip().lower()
        if not relative_ref or not expected_hash:
            raise GraphExecutionError("execution snapshot receipt is incomplete")
        candidate = (self.run_root / relative_ref).resolve()
        try:
            candidate.relative_to(self.run_root.resolve())
        except ValueError as exc:
            raise GraphExecutionError(
                "execution snapshot receipt escapes the run root"
            ) from exc
        payload = read_json(candidate)
        if isinstance(payload, dict):
            if self._snapshot_hash(payload) != expected_hash:
                raise GraphExecutionError("execution snapshot receipt hash mismatch")
            return ExecutionRunSnapshot.model_validate(payload)
        raise GraphExecutionError(
            f"execution snapshot receipt is missing: {relative_ref}"
        )

    def _enforce_run_controls(
        self,
        snapshot: ExecutionRunSnapshot,
        started: float,
    ) -> None:
        if self._cancel_requested.is_set():
            raise GraphCancelledError("run cancellation requested")
        control = self._control()
        if control.get("cancel_requested"):
            self._cancel_requested.set()
            raise GraphCancelledError("run cancellation requested")
        # When mounted inside TurnRunner, the root Turn owns the deadline.
        # Applying the graph-local timer here would restart that budget on
        # every safe-point ``step`` invocation.
        timeout = snapshot.graph.governance.timeout_seconds
        if (
            self._deadline_at is None
            and timeout is not None
            and perf_counter() - started >= timeout
        ):
            raise GraphTimedOutError("run timeout exceeded")
        if self._deadline_at is not None and monotonic() >= self._deadline_at:
            raise GraphTimedOutError("turn timeout exceeded")
        if control.get("pause_requested"):
            self._set_run_status(snapshot, "paused")
            snapshot.updated_at = utc_now()
            self._persist(snapshot)
            self._emit("graph_run_paused")
            raise GraphPaused

    def _write_control(
        self,
        *,
        pause_requested: bool | None = None,
        cancel_requested: bool | None = None,
    ) -> None:
        with self._lock:
            payload = cast(dict[str, object], read_json(self.control_path)) or {
                "pause_requested": False,
                "cancel_requested": False,
            }
            if pause_requested is not None:
                payload["pause_requested"] = pause_requested
            if cancel_requested is not None:
                payload["cancel_requested"] = cancel_requested
            payload["updated_at"] = utc_now().isoformat()
            write_json(self.control_path, payload)

    def _persist(self, snapshot: ExecutionRunSnapshot) -> None:
        started_at = monotonic()
        snapshot.graph = ExecutionGraph.model_validate(
            snapshot.graph.model_dump(mode="python")
        )
        payload = snapshot.model_dump(mode="json")
        receipt = self._write_snapshot_checkpoint(payload, checkpoint_kind="safe_point")
        self._emit(
            "graph_snapshot_commit_started",
            **receipt,
        )
        write_json(self.graph_path, snapshot.graph.model_dump(mode="json"))
        write_json(self.snapshot_path, payload)
        duration = max(0.0, monotonic() - started_at)
        # Keep timing out of the graph itself: persisting these small counters
        # must never trigger another snapshot or copy raw Bundle contents.
        with self._lock:
            metrics_path = self.run_root / "execution_metrics.json"
            previous = cast(Mapping[str, int | float], read_json(metrics_path)) or {}
            metrics = {
                "persistence_count": int(previous.get("persistence_count") or 0) + 1,
                "persistence_last_seconds": round(duration, 6),
                "persistence_seconds": round(
                    float(previous.get("persistence_seconds") or 0) + duration, 6
                ),
                "snapshot_size_bytes": receipt["snapshot_size_bytes"],
            }
            write_json(metrics_path, metrics)
        self._emit(
            "graph_snapshot_persisted",
            **receipt,
            duration_seconds=round(duration, 6),
            persistence_seconds=metrics["persistence_seconds"],
        )

    def _write_snapshot_checkpoint(
        self,
        payload: dict[str, Any],
        *,
        checkpoint_kind: str,
    ) -> dict[str, Any]:
        relative_path = (
            Path("checkpoints") / f"execution_snapshot-{generate_ulid()}.json"
        )
        write_json(self.run_root / relative_path, payload)
        graph = payload["graph"]
        return {
            "snapshot_ref": relative_path.as_posix(),
            "snapshot_hash": self._snapshot_hash(payload),
            "snapshot_size_bytes": len(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ),
            "checkpoint_kind": checkpoint_kind,
            "status": payload.get("status"),
            "graph_revision": graph.get("revision"),
        }

    @staticmethod
    def _snapshot_hash(payload: dict[str, Any]) -> str:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _load_snapshot(self) -> ExecutionRunSnapshot | None:
        payload = read_json(self.snapshot_path)
        return ExecutionRunSnapshot.model_validate(payload) if payload else None

    def _validate_resume_identity(
        self,
        *,
        snapshot: ExecutionRunSnapshot,
        graph: ExecutionGraph,
        run_id: str,
        thread_id: str,
        request_id: str,
    ) -> None:
        if (snapshot.run_id, snapshot.thread_id, snapshot.request_id) != (
            run_id,
            thread_id,
            request_id,
        ):
            raise GraphExecutionError(
                "resume identity does not match persisted execution"
            )
        if snapshot.graph.graph_id != graph.graph_id:
            raise GraphExecutionError("resume graph does not match persisted execution")

    def _record_episodic_memory(self, snapshot: ExecutionRunSnapshot) -> None:
        if self.memory_store is None:
            return
        final_types = {
            contract.artifact_type
            for contract in self.registry.get(
                snapshot.graph.domain_id,
                version=self._graph_domain_version(snapshot),
            ).report_contracts
        }
        gate_rows = [gate.model_dump(mode="json") for gate in snapshot.gate_evaluations]
        for artifact in self.board.list_artifacts(
            run_id=snapshot.run_id,
            status="active",
            artifact_types=final_types,
        ):
            if artifact.artifact_type not in final_types:
                continue
            self.memory_store.add_episode(
                domain_id=snapshot.graph.domain_id,
                memory_type=artifact.artifact_type,
                content=artifact.content,
                source_run_id=snapshot.run_id,
                source_artifact_ids=[artifact.artifact_id],
                gated=True,
                gate_evaluations=[
                    row
                    for row in gate_rows
                    if row.get("artifact_id") == artifact.artifact_id
                ],
                scope=(
                    "user"
                    if snapshot.user_id
                    else "tenant"
                    if snapshot.tenant_id
                    else "domain"
                ),
                tenant_id=snapshot.tenant_id,
                user_id=snapshot.user_id,
            )
