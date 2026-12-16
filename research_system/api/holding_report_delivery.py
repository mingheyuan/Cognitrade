"""Project durable holding reports without changing the stored evidence."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from research_system.api.holding_batch_store import (
    BATCH_FILE,
    FundHoldingBatchNotFound,
    HoldingBatchStore,
)
from research_system.api.holding_report_recovery import terminal_report_error
from research_system.runtime import (
    ArtifactBoard,
    localize_public_error_fields,
    record_runtime_failure,
)


def _parse_invalidated_gaps(gaps: list[str] | None) -> list[str]:
    return list(
        dict.fromkeys([*list(gaps or []), "fund_report_parent_dependency_invalidated"])
    )


def invalidate_delivery(state: Mapping[str, Any], code: str) -> dict[str, object]:
    """Project revoked dependencies only onto supported holdings."""
    invalidated = dict(state)
    invalidated["status"] = "failed"
    invalidated["report_manifest_status"] = "invalidated"
    invalidated["report_manifest_error_code"] = code
    invalidated["data_gap"] = _parse_invalidated_gaps(state.get("data_gap"))
    holdings: list[dict[str, object]] = []
    supported = 0
    for source in state.get("holdings") or []:
        item = dict(source)
        if item.get("supported"):
            supported += 1
            item["status"] = "failed"
            item["failure_reason_code"] = code
            item["report_available"] = False
            item["error"] = (
                "股票 Bundle 或冻结报告 manifest 已失效"
                if state.get("single_stock") else "父基金 PIT Bundle 或冻结报告 manifest 已失效"
            )
            item["data_gap"] = _parse_invalidated_gaps(item.get("data_gap"))
        holdings.append(item)
    invalidated["holdings"] = holdings
    counts = dict(state.get("counts") or {})
    counts.update(
        {
            "supported": supported,
            "queued": 0,
            "running": 0,
            "deliverable": 0,
            "failed": supported,
            "cancelled": 0,
        }
    )
    invalidated["counts"] = counts
    return invalidated


class HoldingReportDelivery(HoldingBatchStore, ABC):
    max_concurrency: int
    llm_max_concurrency: int
    _terminal_report_error = staticmethod(terminal_report_error)

    @abstractmethod
    def _public_delivery_state(
        self,
        state: dict[str, Any],
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
        force_verify: bool = False,
    ) -> dict[str, Any]: ...

    def list_batches(
        self,
        *,
        source_run_id: str | None = None,
        fund_code: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for root in self._batch_roots():
            state = self._read_batch_file(root)
            if state is None:
                continue
            if source_run_id and str(state.get("source_run_id") or "") != source_run_id:
                continue
            if fund_code and str(state.get("fund_code") or "") != str(fund_code):
                continue
            if not self._matches_scope(root, user_id=user_id, tenant_id=tenant_id):
                continue
            rows.append(
                self._public_delivery_state(
                    state,
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
            )
        rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
        return rows

    def detail(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        root = self._batch_root(batch_id)
        self._assert_scope(root, user_id=user_id, tenant_id=tenant_id)
        state = self._read_batch_file(root)
        if state is None:
            raise FundHoldingBatchNotFound(batch_id)
        return self._public_delivery_state(
            state,
            user_id=user_id,
            tenant_id=tenant_id,
        )

    def run_detail(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        state = self.detail(batch_id, user_id=user_id, tenant_id=tenant_id)
        return {
            "mode": "fund_holding_batch",
            "request": self._read_json(self._batch_root(batch_id) / "request.json"),
            "snapshot": state,
            "turn": None,
            "task": {"task_type": "fund_holding_research", "execution_mode": "batch"},
            "artifacts": self.artifacts(
                batch_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )["artifacts"],
        }

    def artifacts(
        self,
        batch_id: str,
        *,
        artifact_type: str | None = None,
        status: str | None = "active",
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        root = self._batch_root(batch_id)
        self._assert_scope(root, user_id=user_id, tenant_id=tenant_id)
        state = self._read_batch_file(root) or {}
        public_state = self._public_delivery_state(
            state,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        rows = ArtifactBoard(root / "artifact_board.jsonl").list_artifacts(
            thread_id=None,
            artifact_type=artifact_type,
            status=status,
        )
        artifact_rows = [row.model_dump(mode="json") for row in rows]
        if public_state.get("report_manifest_status") == "invalidated":
            # Preserve the immutable ArtifactBoard history on disk while
            # projecting the revoked lineage into every public batch view.
            for row in artifact_rows:
                if row.get("artifact_type") != "fund_holding_report_batch":
                    continue
                content = dict(row["content"])
                content.update(
                    {
                        "status": public_state.get("status"),
                        "counts": public_state.get("counts"),
                        "holdings": public_state.get("holdings"),
                        "data_gap": public_state.get("data_gap"),
                        "report_manifest_status": "invalidated",
                    }
                )
                row["content"] = content
                row["risk_flags"] = _parse_invalidated_gaps(row["risk_flags"])
        return {
            "run_id": batch_id,
            "mode": "fund_holding_batch",
            "status": public_state.get("status"),
            "turn": None,
            "artifacts": artifact_rows,
        }

    def history_row(self, batch_id: str) -> dict[str, object]:
        state = self._read_batch_file(self._batch_root(batch_id))
        if state is None:
            raise FundHoldingBatchNotFound(batch_id)
        public_state = self._public_delivery_state(state)
        counts = dict(public_state.get("counts") or {})
        message = (
            f"{public_state.get('fund_name')} 前十大持仓报告："
            f"{counts.get('deliverable', 0)}/{counts.get('supported', 0)} 可交付"
        )
        return {
            "run_id": batch_id,
            "request_id": state.get("request_id"),
            "intent": "fund_holding_research",
            "domain_id": "finance_ashare",
            "mode": "fund_holding_batch",
            "status": public_state.get("status"),
            "graph_id": None,
            "graph_revision": None,
            "updated_at": public_state.get("updated_at"),
            "message": message,
            "display_summary": f"{public_state.get('status')}: {message}",
            "child_run_ids": [
                item.get("child_run_id")
                for item in public_state["holdings"]
                if item.get("child_run_id")
            ],
            "child_run_count": counts.get("supported", 0),
            "task_type": "fund_holding_research",
            "execution_mode": "batch",
        }

    def metrics(self, batch_id: str, **scope: str | None) -> dict[str, object]:
        state = self.detail(batch_id, **scope)
        duration_seconds = self._duration_seconds(state)
        return {
            "run_id": batch_id,
            "status": state["status"],
            "counts": state["counts"],
            "tool_call_count": 0,
            "usage": {
                "tokens": 0,
                "cost": 0.0,
                "duration_seconds": duration_seconds,
            },
            "concurrency": {
                "holding_reports": int(
                    state.get("concurrency") or self.max_concurrency
                ),
                "uzi_llm": int(
                    state.get("llm_concurrency") or self.llm_max_concurrency
                ),
            },
            "node_status_counts": dict(
                Counter(item["status"] for item in state["holdings"])
            ),
            "event_type_counts": {},
            "graph_event_counts": {},
        }

    @staticmethod
    def _duration_seconds(state: Mapping[str, object]) -> float:
        started = str(state.get("created_at") or "").strip()
        finished = str(
            state.get("completed_at") or state.get("updated_at") or ""
        ).strip()
        if not started or not finished:
            return 0.0
        try:
            # Historical files normalized every Z, including dates without a time.
            normalized = (value.replace("Z", "+00:00") for value in (started, finished))
            start_dt, finish_dt = map(datetime.fromisoformat, normalized)
        except ValueError as exc:
            # Legacy batches display zero duration when a timestamp cannot be parsed.
            record_runtime_failure("holdings.read_duration", exc)
            return 0.0
        return round(max((finish_dt - start_dt).total_seconds(), 0.0), 3)

    def steps(self, batch_id: str, **scope: str | None) -> dict[str, object]:
        state = self.detail(batch_id, **scope)
        return {
            "run_id": batch_id,
            "steps": [
                {
                    "node_id": f"holding-{item['rank']}-{item['symbol']}",
                    "capability": "finance.uzi.native.report.compose",
                    "status": item["status"],
                    "objective": f"生成 {item['name']}（{item['symbol']}）UZI 报告",
                    "child_run_id": item.get("child_run_id"),
                }
                for item in state["holdings"]
            ],
            "step_counts": state["counts"],
        }

    def trace(self, batch_id: str, **scope: str | None) -> dict[str, object]:
        state = self.detail(batch_id, **scope)
        return {
            "run_id": batch_id,
            "mode": "fund_holding_batch",
            "source_run_id": state["source_run_id"],
            "source_artifact_id": state["source_artifact_id"],
            "child_runs": [
                {
                    "symbol": item["symbol"],
                    "child_run_id": item.get("child_run_id"),
                    "attempt_run_ids": item.get("attempt_run_ids") or [],
                    "status": item["status"],
                }
                for item in state["holdings"]
            ],
        }

    def is_batch(self, run_id: str) -> bool:
        try:
            batch = (
                self.agent_os.run_store.load_run_paths(run_id).root / BATCH_FILE
            ).is_file()
        except FileNotFoundError:
            # Discovery includes runs that can disappear during enumeration.
            batch = False
        return batch

    def is_hidden_child(self, run_id: str) -> bool:
        try:
            request = self._read_json(
                self.agent_os.run_store.load_run_paths(run_id).root / "request.json"
            )
        except FileNotFoundError:
            # A removed child no longer has a request to identify its parent.
            request = None
        constraints = request.get("constraints") if isinstance(request, dict) else None
        return (
            isinstance(constraints, dict)
            and constraints.get("fund_holding_report_child") is True
        )

    def _public(self, state: Mapping[str, Any]) -> dict[str, object]:
        payload = {
            key: value
            for key, value in state.items()
            if key not in {"request_id", "source_data_gap"}
            and not key.startswith("_report_data_manifest")
        }
        # Batches written by older coordinators only persisted the word
        # ``gated``.  Enrich those immutable historical rows on read from the
        # child ArtifactBoard so users immediately see every critical and fix
        # without regenerating the whole batch.
        payload["holdings"] = [
            dict(item) for item in list(payload.get("holdings") or [])
        ]
        for item in payload["holdings"]:
            error = str(item.get("error") or "")
            child_run_id = str(item.get("child_run_id") or "")
            if item.get("canonical_reused"):
                item["cache_reason"] = (
                    "fixed_manifest_and_pins_match"
                    if self._has_manifest(state)
                    else "legacy_canonical_key_match"
                )
            if child_run_id:
                try:
                    root = self.agent_os.run_store.load_run_paths(child_run_id).root
                except FileNotFoundError:
                    root = None
                if root is not None and item.get("status") == "running":
                    progress = self._read_json(root / "execution_progress.json")
                    if isinstance(progress, dict):
                        item["progress"] = progress
                metrics = (
                    self._read_json(root / "execution_metrics.json")
                    if root is not None
                    else None
                )
                if isinstance(metrics, dict):
                    item["execution_metrics"] = metrics
            if not child_run_id or "子运行以 gated 状态结束" not in error:
                continue
            try:
                detail = self.agent_os.inspect_run(child_run_id)
            except (OSError, KeyError, ValueError) as exc:
                # Retain the stored gate error if its archive cannot be reopened.
                record_runtime_failure("holdings.read_gate", exc)
            else:
                item["error"] = self._terminal_report_error(detail, "gated")
        return cast(dict[str, object], localize_public_error_fields(payload))

    @staticmethod
    def _report_filename(item: Mapping[str, Any]) -> str:
        safe_name = "".join(
            char for char in str(item.get("name") or "") if char not in '\\/:*?"<>|'
        ).strip()
        return f"{int(item.get('rank') or 0):02d}_{item['symbol']}_{safe_name or item['symbol']}.pdf"

    @staticmethod
    def _zip_readme(
        state: Mapping[str, Any], *, included: int, zip_errors: list[str]
    ) -> str:
        lines = [
            "Cognitrade 基金持仓股票研究报告包",
            "",
            f"基金：{state['fund_name']}（{state['fund_code']}）",
            f"持仓披露日期：{state.get('disclosure_date') or '未取得'}",
            f"披露距生成日：{state.get('disclosure_age_days') if state.get('disclosure_age_days') is not None else '未知'} 天",
            f"研究档位：{state['profile']}",
            f"批次状态：{state['status']}",
            f"成功写入PDF：{included}",
            "",
            "基金定期披露持仓不代表当前仍持有相关证券；每份股票结论均独立于基金持仓关系。",
            "",
            "报告状态：",
        ]
        lines.extend(
            (
                f"{int(item['rank']):02d}. {item['symbol']} {item['name']} - {item['status']}"
                + (
                    f"；缺口：{', '.join(item['data_gap'])}"
                    if item.get("data_gap")
                    else ""
                )
            )
            for item in state["holdings"]
        )
        if zip_errors:
            lines.extend(["", "ZIP生成异常：", *[f"- {error}" for error in zip_errors]])
        return "\n".join(lines) + "\n"
