"""Batch snapshots, private frozen manifests and ordered report publication."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any, TypedDict, cast

from research_system.common import parse_optional_record, utc_now_iso
from research_system.market_data import ReportInputError
from research_system.runtime import (
    AgentOS,
    ArtifactBoard,
    Settings,
    append_jsonl,
    finance,
    generate_ulid,
    write_json,
)
from research_system.schemas import ArtifactProducer, ArtifactRecord

BATCH_FILE = "fund_holding_batch.json"


class FundHoldingBatchNotFound(FileNotFoundError):
    pass


class BatchOwner(TypedDict, total=False):
    user_id: str | None
    tenant_id: str | None


def parse_batch_owner(request: object) -> BatchOwner:
    """Older requests need not carry a user or a tenant."""
    return cast(BatchOwner, request or {})


class HoldingBatchStore:
    """Share the coordinator lock across file reads and manifest publication."""

    def __init__(
        self, settings: Settings, agent_os: AgentOS, read: Callable[[Path], object]
    ) -> None:
        self.settings = settings
        self.agent_os = agent_os
        self._read_json = read
        self._lock = RLock()
        self._manifest_cache: OrderedDict[
            tuple[str, str, int, int], dict[str, object]
        ] = OrderedDict()
        self._batch_read_cache: OrderedDict[tuple[str, int, int], dict[str, Any]] = (
            OrderedDict()
        )

    def _write_batch(self, state: dict[str, Any], *, event_type: str) -> None:
        self._externalize_batch_manifest(state)
        state["updated_at"] = utc_now_iso()
        root = self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root
        self._write_run_summary(root, state)
        self._publish_batch_artifact(root, state)
        self._append_batch_events(root, state, event_type)
        # Publish the batch snapshot last so readers never observe a terminal
        # state before its Artifact and terminal SSE event are durable.
        write_json(root / BATCH_FILE, state)

    @staticmethod
    def _write_run_summary(root: Path, state: Mapping[str, Any]) -> None:
        write_json(
            root / "run_state.json",
            {
                "run_id": state["batch_id"],
                "request_id": state["request_id"],
                "intent": "fund_holding_research",
                "status": state["status"],
                "current_phase": "holding_reports",
                "active_agent": "fund_holding_report_coordinator",
                "updated_at": state["updated_at"],
            },
        )
        write_json(
            root / "summary.json",
            {
                "run_id": state["batch_id"],
                "request_id": state["request_id"],
                "intent": "fund_holding_research",
                "domain_id": "finance_ashare",
                "mode": "fund_holding_batch",
                "status": state["status"],
                "message": (
                    f"{state['fund_name']} 持仓股票报告 "
                    f"{state['counts'].get('deliverable', 0)}/{state['counts'].get('supported', 0)} 可交付"
                ),
                "updated_at": state["updated_at"],
            },
        )

    def _publish_batch_artifact(self, root: Path, state: Mapping[str, Any]) -> None:
        board = ArtifactBoard(root / "artifact_board.jsonl")
        previous = board.list_artifacts(
            thread_id=None,
            artifact_type="fund_holding_report_batch",
            status="active",
        )
        artifact_content = {
            key: value
            for key, value in state.items()
            if key not in {"request_id", "source_data_gap"}
            and not key.startswith("_report_data_manifest")
        }
        if state.get("single_stock"):
            source = {
                "type": "market_data_bundle", "id": state["equity_bundle_id"],
                "locator": state["report_manifest_id"],
            }
        elif state.get("source_run_id"):
            source = {
                "type": "fund_snapshot_artifact", "id": state["source_artifact_id"],
                "locator": state["source_run_id"],
            }
        else:
            source = {
                "type": "market_data_bundle", "id": state.get("fund_bundle_id"),
                "locator": state.get("fund_bundle_id"),
            }
        board.add(
            ArtifactRecord(
                artifact_type="fund_holding_report_batch",
                run_id=state["batch_id"],
                thread_id=f"batch:{state['batch_id']}",
                request_id=state["request_id"],
                user_id=parse_batch_owner(self._read_json(root / "request.json")).get(
                    "user_id"
                ),
                tenant_id=parse_batch_owner(self._read_json(root / "request.json")).get(
                    "tenant_id"
                ),
                producer=ArtifactProducer(
                    executor="fund_holding_report_coordinator",
                    capability="finance.fund.holding_reports",
                    node_id="fund-holding-report-batch",
                    domain_id="finance_ashare",
                ),
                content=artifact_content,
                source_refs=[source],
                confidence=(
                    1.0
                    if state["status"] == "completed"
                    else 0.6
                    if state["counts"].get("deliverable")
                    else 0.0
                ),
                risk_flags=list(state.get("data_gap") or []),
                supersedes_artifact_id=previous[-1].artifact_id if previous else None,
                metadata={"profile": state["profile"], "managed_batch": True},
            )
        )

    @staticmethod
    def _append_batch_events(
        root: Path, state: Mapping[str, Any], event_type: str
    ) -> None:
        event = {
            "event_id": generate_ulid(),
            "request_id": state["request_id"],
            "run_id": state["batch_id"],
            "thread_id": f"batch:{state['batch_id']}",
            "intent": "fund_holding_research",
            "event_type": event_type,
            "phase": "holding_reports",
            "actor": "fund_holding_report_coordinator",
            "agent": "fund_holding_report_coordinator",
            "message": f"基金持仓报告批次状态：{state['status']}",
            "payload": {"status": state["status"], "counts": state["counts"]},
            "artifacts": [],
            "created_at": state["updated_at"],
        }
        append_jsonl(root / "events.jsonl", event)
        append_jsonl(root / "execution_events.jsonl", event)
        if state["status"] in {"completed", "completed_partial", "failed", "cancelled"}:
            append_jsonl(
                root / "execution_events.jsonl",
                {
                    **event,
                    "event_id": generate_ulid(),
                    "event_type": "assistant_message_ready",
                    "delivery_status": state["status"],
                    "message": (
                        f"{state['fund_name']} 持仓股票报告已结束："
                        f"{state['counts'].get('deliverable', 0)}/"
                        f"{state['counts'].get('supported', 0)} 可交付。"
                    ),
                },
            )

    def _load_batch(self, batch_id: str, **scope: str | None) -> dict[str, Any]:
        root = self._batch_root(batch_id)
        self._assert_scope(root, **scope)
        state = self._read_batch_file(root)
        if state is None:
            raise FundHoldingBatchNotFound(batch_id)
        return state

    @staticmethod
    def _has_manifest(state: Mapping[str, object]) -> bool:
        return parse_optional_record(state.get("_report_data_manifest")) is not None or bool(
            state.get("_report_data_manifest_ref")
        )

    def _read_batch_file(self, root: Path) -> dict[str, Any] | None:
        """Cache old inline files on read, but never migrate them just to display progress."""
        path = root / BATCH_FILE
        if not path.is_file():
            return None
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            payload = self._batch_read_cache.get(key)
            if payload is None:
                raw = parse_optional_record(self._read_json(path))
                if raw is None:
                    return None
                payload = raw
                self._batch_read_cache[key] = payload
                while len(self._batch_read_cache) > 2:
                    self._batch_read_cache.popitem(last=False)
            self._batch_read_cache.move_to_end(key)
            # Mutable coordination state is caller-owned; the large frozen
            # input is shared read-only until an explicit consumer loads it.
            result = deepcopy(
                {
                    name: value
                    for name, value in payload.items()
                    if name != "_report_data_manifest"
                }
            )
            if "_report_data_manifest" in payload:
                result["_report_data_manifest"] = payload["_report_data_manifest"]
            return result

    def _manifest_for_state(
        self, state: Mapping[str, object]
    ) -> dict[str, object] | None:
        """Load exactly the frozen content, never replace it with newer evidence."""
        content_hash = finance.report_recovery.content_hash

        inline = parse_optional_record(state.get("_report_data_manifest"))
        relative = str(state.get("_report_data_manifest_ref") or "")
        if not relative:
            return inline
        digest = str(state.get("_report_data_manifest_content_hash") or "")
        root = self.agent_os.run_store.load_run_paths(
            str(state["batch_id"])
        ).root.resolve()
        path = (root / relative).resolve()
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or Path(relative).is_absolute()
            or relative != f"inputs/report-data-manifest-{digest}.json"
            or not path.is_relative_to(root)
            or not path.is_file()
        ):
            raise ReportInputError(
                "report_manifest_reference_invalid",
                "冻结 Manifest 引用无效或不在本批次目录中",
            )
        if inline is not None and content_hash(inline) != digest:
            raise ReportInputError(
                "report_manifest_content_mismatch",
                "冻结 Manifest 内容不一致，不能混入新证据",
            )
        stat = path.stat()
        key = (str(path), digest, stat.st_mtime_ns, stat.st_size)
        with self._lock:
            manifest = self._manifest_cache.get(key)
            if manifest is None:
                raw = parse_optional_record(self._read_json(path))
                if raw is None or content_hash(raw) != digest:
                    raise ReportInputError(
                        "report_manifest_content_mismatch",
                        "冻结 Manifest 文件内容校验失败，请恢复原始输入",
                    )
                manifest = raw
                self._manifest_cache[key] = manifest
                while len(self._manifest_cache) > 2:
                    self._manifest_cache.popitem(last=False)
            self._manifest_cache.move_to_end(key)
            return manifest

    def _externalize_batch_manifest(self, state: dict[str, object]) -> None:
        """Write one immutable input on creation/explicit update, not on reads."""
        inline = parse_optional_record(state.get("_report_data_manifest"))
        if inline is None:
            return
        content_hash = finance.report_recovery.content_hash

        digest = content_hash(inline)
        if state.get("_report_data_manifest_ref"):
            self._manifest_for_state(
                state
            )  # Reject attempts to replace frozen evidence.
        else:
            root = self.agent_os.run_store.load_run_paths(
                str(state["batch_id"])
            ).root.resolve()
            relative = f"inputs/report-data-manifest-{digest}.json"
            path = (root / relative).resolve()
            if not path.is_relative_to(root):
                raise ReportInputError(
                    "report_manifest_reference_invalid",
                    "冻结 Manifest 输入目录不在本批次内",
                )
            with self._lock:
                if not path.exists():
                    write_json(path, inline)
                state["_report_data_manifest_ref"] = relative
                state["_report_data_manifest_content_hash"] = digest
                self._manifest_for_state(state)
        state.pop("_report_data_manifest", None)

    def _batch_root(self, batch_id: str) -> Path:
        try:
            root = self.agent_os.run_store.load_run_paths(batch_id).root
        except FileNotFoundError as exc:
            raise FundHoldingBatchNotFound(batch_id) from exc
        if not (root / BATCH_FILE).is_file():
            raise FundHoldingBatchNotFound(batch_id)
        return root

    def _batch_roots(self) -> list[Path]:
        root = self.settings.runs_root
        if not root.exists():
            return []
        return [
            path
            for path in sorted(root.iterdir(), reverse=True)
            if path.is_dir() and (path / BATCH_FILE).is_file()
        ]

    def _matches_scope(
        self, root: Path, *, user_id: str | None, tenant_id: str | None
    ) -> bool:
        request = parse_optional_record(self._read_json(root / "request.json"))
        if request is None:
            return False
        if user_id is not None and request.get("user_id") != user_id:
            return False
        return not (tenant_id is not None and request.get("tenant_id") != tenant_id)

    def _assert_scope(
        self, root: Path, *, user_id: str | None = None, tenant_id: str | None = None
    ) -> None:
        if not self._matches_scope(root, user_id=user_id, tenant_id=tenant_id):
            raise FundHoldingBatchNotFound(root.name)
