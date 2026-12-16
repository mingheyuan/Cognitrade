"""Read owner-scoped snapshots, requests and events for Agent OS runs."""

from __future__ import annotations

from typing import Protocol

from research_system.common import (
    iter_records,
    parse_optional_record,
    parse_required_record,
)
from research_system.runtime import (
    AgentOS,
    localize_runtime_event,
    read_json,
    read_jsonl,
)
from research_system.schemas import ExecutionRunSnapshot, RequestEnvelope


class BatchViews(Protocol):
    def is_batch(self, run_id: str) -> bool: ...
    def is_hidden_child(self, run_id: str) -> bool: ...
    def require_child_report_lineage(
        self,
        child_run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None: ...
    def history_row(self, batch_id: str) -> dict[str, object]: ...
    def detail(
        self,
        batch_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object]: ...
    def run_detail(
        self,
        batch_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object]: ...
    def artifacts(
        self,
        batch_id: str,
        *,
        artifact_type: str | None = ...,
        status: str | None,
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object]: ...
    def trace(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def steps(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def metrics(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def cancel(
        self,
        batch_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object]: ...


class RunAccess:
    """Run-backed views share the same request scope and lineage rules."""

    agent_os: AgentOS
    _fund_holding_reports: BatchViews | None

    def _require_fund_child_lineage(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None:
        """Apply one fail-closed guard to every hidden-child delivery surface."""

        holding_reports = self._fund_holding_reports
        if holding_reports is None or not holding_reports.is_hidden_child(run_id):
            return
        holding_reports.require_child_report_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )

    def _snapshot(self, run_id: str) -> ExecutionRunSnapshot:
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            raise ValueError(
                "core Agent Loop runs do not have an ExecutionGraph snapshot"
            )
        return ExecutionRunSnapshot.model_validate(detail["snapshot"])

    def _run_matches_scope(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> bool:
        if user_id is None and tenant_id is None:
            return True
        try:
            request = parse_optional_record(read_json(self.agent_os.run_store.load_run_paths(run_id).request))
        except FileNotFoundError:
            # A disappearing run cannot establish a match for a scoped request.
            request = None
        if request is None:
            return False
        if (
            request.get("user_id") in (None, "")
            and request.get("tenant_id") in (None, "")
            and user_id == "api_token"
            and tenant_id == "api_token"
        ):
            return True
        if user_id is not None and request.get("user_id") != user_id:
            return False
        return not (tenant_id is not None and request.get("tenant_id") != tenant_id)

    def _assert_run_scope(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None:
        if not self._run_matches_scope(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        ):
            # Do not disclose whether a run exists in another principal's scope.
            raise FileNotFoundError(f"run not found: {run_id}")

    def _request_envelope(self, run_id: str) -> RequestEnvelope:
        root = self.agent_os.run_store.load_run_paths(run_id).root
        payload = parse_required_record(
            read_json(root / "request.json"), lambda: ValueError(f"missing request payload: {run_id}")
        )
        return RequestEnvelope.model_validate(payload)

    def _execution_events(self, run_id: str) -> list[dict[str, object]]:
        root = self.agent_os.run_store.load_run_paths(run_id).root
        return [
            localize_runtime_event(row)
            for row in iter_records(read_jsonl(root / "execution_events.jsonl"))
        ]

    def _thread_payload(
        self,
        run_id: str,
        snapshot: ExecutionRunSnapshot,
    ) -> dict[str, object]:
        detail = self.agent_os.inspect_run(run_id)
        return {
            "run_id": run_id,
            "thread_id": snapshot.thread_id,
            "scope": "execution_graph",
            "scope_thread_ids": [snapshot.thread_id],
            "snapshot": snapshot.model_dump(mode="json"),
            "artifacts": detail.get("artifacts") or [],
            "events": self._execution_events(run_id),
        }

    @staticmethod
    def _intent(snapshot: ExecutionRunSnapshot) -> str:
        return str(
            snapshot.graph.metadata.get("intent")
            or snapshot.graph.intent
            or f"domain:{snapshot.graph.domain_id}"
        )
