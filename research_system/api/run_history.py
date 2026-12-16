"""Scoped history, message selection and file-backed replay for Agent OS."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from threading import RLock
from typing import Any

from research_system.api.run_access import RunAccess
from research_system.common import iter_records, parse_optional_record, parse_records
from research_system.runtime import read_json, record_runtime_failure
from research_system.schemas import ExecutionRunSnapshot, MainAgentState

_FileStamp = tuple[int, int, int]
_RunFingerprint = tuple[_FileStamp | None, ...]


def _parse_artifact_message(artifacts: list[object] | None) -> str | None:
    for artifact in iter_records(reversed(artifacts or [])):
        content = parse_optional_record(artifact.get("content"))
        if content is not None:
            artifact_type = str(artifact.get("artifact_type") or "")
            if artifact_type == "assistant_message" and content.get("message"):
                return str(content["message"]).strip()
            if artifact_type == "research_report":
                report_message = content.get("conclusion") or content.get("summary")
                if report_message:
                    return str(report_message).strip()
    return None


class RunHistory(RunAccess):
    """History rows and replay share a single scoped view of each run."""

    _REPLAY_CACHE_MAX = 16
    _REPLAY_WATCHED_FILES = (
        "execution_snapshot.json",
        "turn_state.json",
        "task_state.json",
        "main_agent_state.json",
        "artifact_board.jsonl",
        "events.jsonl",
        "execution_events.jsonl",
        "agent_os_request.json",
        "request.json",
        "run_state.json",
        "agent_os_pending.json",
    )

    def __init__(self) -> None:
        self._replay_cache: OrderedDict[
            str, tuple[_RunFingerprint, dict[str, object]]
        ] = OrderedDict()
        self._replay_cache_lock = RLock()

    def _parse_history_summary(
        self, run_id: str, detail: Mapping[str, Any]
    ) -> dict[str, object]:
        mode = detail.get("mode")
        if mode == "pending":
            pending = dict(detail.get("snapshot") or {})
            return {
                "run_id": run_id,
                "request_id": pending.get("request_id"),
                "intent": pending.get("intent") or "agent_os.pending",
                "domain_id": None,
                "mode": "pending",
                "status": pending.get("status", "received"),
                "graph_id": None,
                "graph_revision": None,
                "updated_at": pending.get("updated_at"),
            }
        if mode == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            return {
                "run_id": run_id,
                "request_id": state.request_id,
                "intent": state.intent or "core.conversation.answer",
                "domain_id": None,
                "mode": "core",
                "status": state.status,
                "graph_id": None,
                "graph_revision": None,
                "updated_at": state.updated_at,
            }
        snapshot = ExecutionRunSnapshot.model_validate(detail["snapshot"])
        return {
            "run_id": run_id,
            "request_id": snapshot.request_id,
            "intent": self._intent(snapshot),
            "domain_id": snapshot.graph.domain_id,
            "mode": "graph",
            "status": snapshot.status,
            "graph_id": snapshot.graph.graph_id,
            "graph_revision": snapshot.graph.revision,
            "updated_at": snapshot.updated_at,
        }

    def _parse_history_row(
        self,
        run_id: str,
        detail: Mapping[str, Any],
        row: Mapping[str, object],
    ) -> dict[str, object]:
        message = self._parse_history_message(run_id, detail)
        status = str(row.get("status") or "unknown")
        turn = detail.get("turn") or {}
        task = detail.get("task") or {}
        return {
            **row,
            "turn_id": turn.get("turn_id"),
            "task_type": turn.get("task_type") or task.get("task_type"),
            "execution_mode": turn.get("execution_mode") or task.get("execution_mode"),
            "task_selection": turn.get("task_selection") or {},
            "child_turn_ids": [
                item.get("child_turn_id")
                for item in parse_records(turn.get("child_turns"))
                if item.get("child_turn_id")
            ],
            "message": message,
            "display_summary": f"{status}: {message}"
            if message
            else f"{status}: Agent OS run",
        }

    def _parse_history_message(self, run_id: str, detail: Mapping[str, Any]) -> str:
        state = detail.get("snapshot") or {}
        if detail.get("mode") == "core":
            message = str(state.get("assistant_message") or "").strip()
            if message:
                return message
        if detail.get("mode") == "pending":
            message = str(state.get("clarification_question") or "").strip()
            if message:
                return message
        message_from_artifact = _parse_artifact_message(detail.get("artifacts"))
        if message_from_artifact is not None:
            return message_from_artifact
        response = parse_optional_record(
            read_json(self.agent_os.run_store.load_run_paths(run_id).root / "response.json")
        )
        if response is not None and response.get("message"):
            return str(response["message"]).strip()
        request = detail.get("request") or {}
        return str(request.get("user_query") or "").strip()

    def history(
        self,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, object]] = []
        for row in self.agent_os.run_store.list_runs():
            run_id = str(row.get("run_id") or "").strip()
            if not run_id:
                continue
            if not self._run_matches_scope(
                run_id, user_id=user_id, tenant_id=tenant_id
            ):
                continue
            holding_reports = self._fund_holding_reports
            if holding_reports is not None and holding_reports.is_hidden_child(run_id):
                continue
            if holding_reports is not None and holding_reports.is_batch(run_id):
                rows.append(holding_reports.history_row(run_id))
                continue
            try:
                detail = self.agent_os.inspect_run(run_id)
            except (FileNotFoundError, KeyError, ValueError) as exc:
                # One missing or incomplete snapshot must not hide the rest of the history.
                record_runtime_failure("runs.inspect_history", exc)
                continue
            summary = self._parse_history_summary(run_id, detail)
            rows.append(self._parse_history_row(run_id, detail, summary))
        return rows

    def _run_stat_fingerprint(self, run_id: str) -> _RunFingerprint | None:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except OSError as exc:
            # Bypass the replay cache so the authoritative read decides run availability.
            record_runtime_failure("runs.stat_replay", exc)
            return None
        parts: list[_FileStamp | None] = []
        for name in self._REPLAY_WATCHED_FILES:
            path = root / name
            try:
                st = path.stat()
                parts.append((st.st_ino, st.st_size, st.st_mtime_ns))
            except OSError:
                # Several watched files appear only when a run reaches a later phase.
                parts.append(None)
        return tuple(parts)

    def replay(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            detail = holding_reports.run_detail(
                run_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            return {
                **detail,
                "run_id": run_id,
                "events": self._execution_events(run_id),
            }
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        fingerprint = self._run_stat_fingerprint(run_id)
        if fingerprint is not None:
            with self._replay_cache_lock:
                cached = self._replay_cache.get(run_id)
                if cached is not None and cached[0] == fingerprint:
                    self._replay_cache.move_to_end(run_id)
                    return dict(cached[1])
        payload = self._parse_replay(run_id)
        if fingerprint is not None:
            with self._replay_cache_lock:
                self._replay_cache[run_id] = (fingerprint, payload)
                self._replay_cache.move_to_end(run_id)
                while len(self._replay_cache) > self._REPLAY_CACHE_MAX:
                    self._replay_cache.popitem(last=False)
        return dict(payload)

    def _parse_replay(self, run_id: str) -> dict[str, object]:
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "artifacts": [],
                "task": detail.get("task"),
                "events": self._execution_events(run_id),
            }
        if detail.get("mode") == "core":
            return {
                "run_id": run_id,
                "mode": "core",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "artifacts": detail.get("artifacts") or [],
                "turn": detail.get("turn"),
                "task": detail.get("task"),
                "events": self._execution_events(run_id),
            }
        snapshot = self.agent_os.replay(run_id)
        return {
            "run_id": run_id,
            "request": detail.get("request"),
            "snapshot": snapshot.model_dump(mode="json"),
            "turn": detail.get("turn"),
            "task": detail.get("task"),
            "artifacts": detail.get("artifacts") or [],
            "events": self._execution_events(run_id),
        }
