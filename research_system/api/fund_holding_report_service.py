from __future__ import annotations

import re
import zipfile
from collections import Counter, OrderedDict
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from threading import RLock
from typing import Any
from zoneinfo import ZoneInfo

from domain_packs.finance_ashare.holding_reports import (
    StaleHoldingsConfirmationRequired,
    freeze_fund_holdings,
    require_stale_confirmation,
)
from domain_packs.finance_ashare.reporting import (
    render_uzi_native_html,
    render_uzi_native_pdf,
)
from research_system.common.timeutil import utc_now_iso
from research_system.market_data.report_inputs import (
    ReportInputError,
    bundle_hashes_for_symbols,
    normalize_manifest,
    slots_for_manifest,
)
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.presentation.display import (
    localize_public_error_fields,
    localize_runtime_error,
)
from research_system.runtime.storage.jsonl import append_jsonl, read_json, write_json
from research_system.schemas.artifacts import ArtifactProducer, ArtifactRecord
from research_system.schemas.protocol import RequestEnvelope

_BATCH_FILE = "fund_holding_batch.json"
_TERMINAL_ITEM_STATUSES = {
    "completed", "completed_partial", "failed", "cancelled", "unsupported"
}
_DELIVERABLE_ITEM_STATUSES = {"completed"}
_RECOVERABLE_RUN_STATUSES = {"running", "paused", "waiting_approval", "gated", "timed_out", "failed", "cancelled"}


class FundHoldingBatchNotFound(FileNotFoundError):
    pass


class FundHoldingBatchConflict(ValueError):
    pass


class FundHoldingReportsUnavailable(ValueError):
    pass


class FundHoldingReportService:
    """Persist and supervise one fund-to-stock-report fan-out outside Pack logic."""

    def __init__(self, *, settings, agent_os, run_service) -> None:
        self.settings = settings
        self.agent_os = agent_os
        self.run_service = run_service
        self.max_concurrency = max(
            1,
            min(int(getattr(settings, "fund_holding_report_concurrency", 2)), 5),
        )
        self.llm_max_concurrency = max(
            1,
            int(getattr(settings, "uzi_llm_max_concurrency", 2)),
        )
        self.max_auto_retries = max(
            0,
            int(getattr(settings, "fund_holding_report_max_auto_retries", 3)),
        )
        self._lock = RLock()
        self._manifest_cache: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
        self._batch_read_cache: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrency,
            thread_name_prefix="cognitrade-fund-holding",
        )
        self._futures: dict[str, Future] = {}
        self._closed = False
        binder = getattr(run_service, "bind_fund_holding_reports", None)
        if callable(binder):
            binder(self)
        self._recover_batches()

    def close(self) -> None:
        self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)

    def recover_pending_batches(self) -> None:
        """Resume persisted batches after the DB report boundary is bound."""

        self._recover_batches()

    @property
    def report_input_service(self):
        """Resolve the optional DB-backed Bundle boundary lazily.

        The API lifespan binds it after the shared database is constructed, so
        the holding coordinator must not snapshot the value in ``__init__``.
        """

        return getattr(self.run_service, "report_input_service", None)

    def _has_fund_report_lineage(self) -> bool:
        service = self.report_input_service
        return bool(
            service is not None
            and getattr(service, "has_fund_report_lineage", False)
        )

    def resolve_fund_input(
        self,
        *,
        fund_code: str,
        as_of_date: date | str,
        fund_bundle_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Read the authoritative fund disclosure without acquiring any data.

        Non-database test/legacy gateways retain their old run-based entry.
        Once the database boundary is configured, an unavailable Bundle is an
        explicit input error, never a reason to fall back to a stale run.
        """

        resolver = getattr(self.report_input_service, "resolve_fund_report_parent", None)
        if not self._has_fund_report_lineage() or not callable(resolver):
            return None
        resolved = resolver(
            fund_code=fund_code,
            as_of_date=as_of_date,
            fund_bundle_id=fund_bundle_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        payload = dict(resolved["payload"])
        target_date = date.fromisoformat(str(as_of_date)[:10])
        disclosure_date = date.fromisoformat(str(payload["disclosure_date"])[:10])
        age = (target_date - disclosure_date).days
        frozen = {
            **payload,
            "source_artifact_id": payload.get("source_artifact_id") or "",
            "fund_bundle_id": resolved["fund_bundle_id"],
            "fund_bundle_manifest_hash": resolved["bundle_manifest_hash"],
            "fund_snapshot_id": resolved["snapshot_id"],
            "top_n": 10,
            "disclosure_age_days": age,
            "stale_level": "confirmation_required" if age > 180 else "warning" if age > 120 else "current",
            "data_gap": [],
            "holdings": [
                {
                    **dict(row),
                    "canonical_symbol": row["symbol"],
                    "symbol": row["code"],
                    "market": "A",
                    "supported": True,
                    "status": "queued",
                    "target_security_weight_pct": row.get("disclosed_weight_pct"),
                }
                for row in payload["holdings"]
            ],
        }
        return {
            "frozen": frozen,
            "fund_payload": {
                **payload,
                "fund_bundle_id": resolved["fund_bundle_id"],
                "fund_bundle_manifest_hash": resolved["bundle_manifest_hash"],
                "fund_snapshot_id": resolved["snapshot_id"],
                "disclosure_age_days": age,
                "stale_level": frozen["stale_level"],
                "report_allowed": True,
                "critical_count": 0,
                "point_in_time_verified": True,
                "availability": {
                    "published_at": payload["availability_at"],
                    "cutoff_at": payload["cutoff_at"],
                    "source": "frozen_fund_bundle",
                },
                "research_mode": "asof_reconstruction" if target_date < datetime.now(ZoneInfo("Asia/Shanghai")).date() else "current_day",
            },
        }

    def _trusted_fund_manifest(
        self,
        manifest: dict[str, Any],
        *,
        fund_code: str,
        symbols: Iterable[str],
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, Any]:
        service = self.report_input_service
        loader = getattr(service, "load_fund_report_manifest", None)
        if callable(loader):
            return loader(
                manifest,
                fund_code=fund_code,
                expected_symbols=symbols,
                user_id=user_id,
                tenant_id=tenant_id,
            )
        return normalize_manifest(manifest, expected_symbols=list(symbols))

    @staticmethod
    def _supported_symbols(state: dict[str, Any]) -> list[str]:
        return [
            str(item.get("symbol") or "").strip()
            for item in state.get("holdings") or []
            if item.get("supported") and str(item.get("symbol") or "").strip()
        ]

    @staticmethod
    def _assert_source_matches_fund_manifest(
        frozen: dict[str, Any],
        manifest: dict[str, Any],
    ) -> None:
        """Keep the legacy display artifact aligned with the DB authority."""

        holdings = [
            dict(item)
            for item in frozen.get("holdings") or []
            if isinstance(item, dict)
        ]
        manifest_items = [
            dict(item)
            for item in manifest.get("items") or []
            if isinstance(item, dict)
        ]

        def code(value: object) -> str:
            match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(value or "").upper())
            return match.group(1) if match else str(value or "").strip().upper()

        if (
            len(holdings) != 10
            or any(not item.get("supported") for item in holdings)
            or [code(item.get("symbol")) for item in holdings]
            != [code(item.get("symbol")) for item in manifest_items]
        ):
            raise ReportInputError(
                "fund_holding_portfolio_mismatch",
                "原基金快照必须与父基金 PIT Bundle 的前十大 A 股顺序完全一致",
            )
        for holding, item in zip(holdings, manifest_items, strict=True):
            try:
                matches = abs(
                    float(holding.get("fund_weight_pct"))
                    - float(item.get("weight"))
                ) <= 1e-8
            except (TypeError, ValueError):
                matches = False
            if not matches:
                raise ReportInputError(
                    "fund_holding_weight_mismatch",
                    f"{holding.get('symbol')} 的原基金快照权重与父基金 Bundle 不一致",
                )

    def freeze_report_inputs(
        self,
        symbols: Iterable[str],
        *,
        as_of_date: date | str,
        profile: str,
        pin_set_hash: str,
        user_id: str | None,
        tenant_id: str | None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        service = self.report_input_service
        if service is None:
            return None
        resolved_context = dict(context or {})
        from research_system.strategies.runtime_pins import deployed_workflow_pins
        runtime_pins = deployed_workflow_pins(self.settings)
        published_pins = dict(resolved_context.get("published_workflow_pins") or {})
        for key, value in published_pins.items():
            if key in runtime_pins and runtime_pins[key] != value:
                raise ReportInputError("published_workflow_changed", f"已发布策略 {key} 与当前运行版本不同，请使用对应运行环境或发布新版本")
        workflow_pins = {**runtime_pins, "strategy_pin_set_hash": pin_set_hash, "research_profile": profile}
        fund_code = str(resolved_context.get("fund_code") or "").strip()
        if fund_code and callable(getattr(service, "freeze_fund_holdings", None)):
            return service.freeze_fund_holdings(
                fund_code=fund_code,
                expected_symbols=symbols,
                as_of_date=as_of_date,
                tenant_id=tenant_id,
                user_id=user_id,
                workflow_pins=workflow_pins,
                context=resolved_context,
                fund_bundle_id=str(
                    resolved_context.get("fund_bundle_id") or ""
                ).strip()
                or None,
            )
        return service.freeze_symbols(
            symbols,
            as_of_date=as_of_date,
            tenant_id=tenant_id,
            user_id=user_id,
            workflow_pins=workflow_pins,
            context=resolved_context,
        )

    def frozen_report_manifest(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the original immutable manifest for node-level recovery."""

        state = self._load_batch(batch_id, user_id=user_id, tenant_id=tenant_id)
        manifest = self._manifest_for_state(state)
        if not isinstance(manifest, dict):
            return None
        self._trusted_fund_manifest(
            manifest,
            fund_code=str(state.get("fund_code") or ""),
            symbols=self._supported_symbols(state),
            user_id=user_id,
            tenant_id=tenant_id,
        )
        # Trust checks may materialise current projections of the same DB
        # records; recovery still consumes the exact original frozen body.
        return manifest

    def revise_report_inputs(self, batch_id: str, *, symbols: list[str],
                             user_id: str | None = None, tenant_id: str | None = None) -> dict[str, Any]:
        original = self.frozen_report_manifest(batch_id, user_id=user_id, tenant_id=tenant_id)
        if original is None or self.report_input_service is None:
            raise ReportInputError("report_manifest_missing", "原报告没有可修订的冻结输入")
        revised = self.report_input_service.revise_manifest(
            manifest_id=original["manifest_id"], manifest_hash=original["manifest_hash"],
            symbols=symbols, tenant_id=tenant_id, user_id=user_id,
        )
        return {"manifest_id": revised["manifest_id"], "manifest_hash": revised["manifest_hash"]}

    def load_revised_report_inputs(self, reference: dict[str, Any], *, fund_code: str,
                                   symbols: list[str], user_id: str | None = None,
                                   tenant_id: str | None = None) -> dict[str, Any]:
        manifest = self.report_input_service.load_manifest_reference(
            manifest_id=reference["manifest_id"], manifest_hash=reference["manifest_hash"],
            tenant_id=tenant_id, user_id=user_id,
        )
        return self._trusted_fund_manifest(manifest, fund_code=fund_code, symbols=symbols,
                                           tenant_id=tenant_id, user_id=user_id)

    def create_batch(
        self,
        source_run_id: str | None = None,
        *,
        fund_code: str,
        profile: str,
        source_artifact_id: str | None = None,
        confirm_stale: bool = False,
        force: bool = False,
        top_n: int = 10,
        as_of_date: date | str | None = None,
        pin_set_hash: str | None = None,
        canonical_reuse: dict[str, dict[str, Any]] | None = None,
        selected_symbols: Iterable[str] | None = None,
        report_manifest: dict[str, Any] | None = None,
        fund_bundle_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_profile = self._profile(profile)
        if self._has_fund_report_lineage() and int(top_n) != 10:
            raise ReportInputError(
                "fund_top_ten_required",
                "数据库基金报告路径必须且只能分析前十大持仓",
            )
        normalized_as_of_date = str(
            as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        )[:10]
        if report_manifest is not None:
            parent_dependencies = list(report_manifest.get("dependencies") or [])
            for dependency in parent_dependencies:
                if dependency.get("dependency_kind") == "fund_top_holdings":
                    pinned_parent = str(dependency.get("bundle_id") or "")
                    if fund_bundle_id and pinned_parent != fund_bundle_id:
                        raise ReportInputError("fund_bundle_manifest_mismatch", "基金 Bundle 与冻结 Manifest 不一致")
                    fund_bundle_id = pinned_parent or fund_bundle_id
        bundle_input = self.resolve_fund_input(
            fund_code=fund_code,
            as_of_date=normalized_as_of_date,
            fund_bundle_id=fund_bundle_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        if bundle_input is not None:
            frozen = bundle_input["frozen"]
            fund_bundle_id = frozen["fund_bundle_id"]
        else:
            if not source_run_id:
                raise ReportInputError("fund_bundle_unavailable", "缺少基金 Bundle；旧入口必须提供来源运行")
            payload = self.run_service.artifacts(
                source_run_id,
                artifact_type="fund_snapshot",
                status="active",
                user_id=user_id,
                tenant_id=tenant_id,
            )
            frozen = freeze_fund_holdings(
                list(payload.get("artifacts") or []),
                fund_code=fund_code,
                source_artifact_id=source_artifact_id,
                top_n=top_n,
                now=date.fromisoformat(normalized_as_of_date),
            )
        require_stale_confirmation(frozen, confirmed=confirm_stale)
        normalized_pin_set_hash = str(pin_set_hash or "legacy-unpinned")
        supported_symbols = [
            str(row.get("symbol") or "").strip()
            for row in frozen.get("holdings") or []
            if bool(row.get("supported")) and str(row.get("symbol") or "").strip()
        ]
        if report_manifest is None and self.report_input_service is not None:
            report_manifest = self.freeze_report_inputs(
                supported_symbols,
                as_of_date=normalized_as_of_date,
                profile=normalized_profile,
                pin_set_hash=normalized_pin_set_hash,
                user_id=user_id,
                tenant_id=tenant_id,
                context={
                    "source_run_id": source_run_id,
                    "source_fund_artifact_id": frozen["source_artifact_id"],
                    "fund_code": frozen["fund_code"],
                    "fund_bundle_id": fund_bundle_id,
                    "holdings": list(frozen.get("holdings") or []),
                },
            )
        if report_manifest is not None:
            report_manifest = self._trusted_fund_manifest(
                report_manifest,
                fund_code=str(frozen["fund_code"]),
                symbols=supported_symbols,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            if self._has_fund_report_lineage():
                self._assert_source_matches_fund_manifest(frozen, report_manifest)
        report_manifest_hash = str((report_manifest or {}).get("manifest_hash") or "legacy-unverified")
        bundle_manifest_hashes = bundle_hashes_for_symbols(
            report_manifest,
            supported_symbols,
        )
        reusable = {
            str(symbol): dict(payload)
            for symbol, payload in (canonical_reuse or {}).items()
            if isinstance(payload, dict)
        }
        selected = (
            {str(symbol).strip() for symbol in selected_symbols if str(symbol).strip()}
            if selected_symbols is not None
            else None
        )
        with self._lock:
            existing = self._find_existing(
                source_run_id=source_run_id,
                source_artifact_id=str(frozen["source_artifact_id"]),
                fund_code=str(frozen["fund_code"]),
                profile=normalized_profile,
                top_n=int(frozen["top_n"]),
                as_of_date=normalized_as_of_date,
                pin_set_hash=normalized_pin_set_hash,
                report_manifest_hash=report_manifest_hash,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            # Explicit regeneration creates history only after the matching
            # batch is terminal; it must never duplicate active stock work.
            if existing is not None and (
                existing.get("status") == "running" or not force
            ):
                return existing

            batch_id = generate_ulid()
            request = RequestEnvelope(
                intent="fund_holding_research",
                user_query=(
                    f"为基金 {frozen['fund_name']}（{frozen['fund_code']}）的最新披露前 {frozen['top_n']} 大持仓"
                    f"生成 {normalized_profile} 档股票报告"
                ),
                user_id=user_id,
                tenant_id=tenant_id,
                idempotency_key=f"fund-holding-batch:{batch_id}",
                slots={
                    "source_fund_run_id": source_run_id,
                    "source_fund_artifact_id": frozen["source_artifact_id"],
                    "fund_code": frozen["fund_code"],
                    "research_profile": normalized_profile,
                    "top_n": int(frozen["top_n"]),
                    "as_of_date": normalized_as_of_date,
                    "pin_set_hash": normalized_pin_set_hash,
                    "report_manifest_id": (report_manifest or {}).get("manifest_id"),
                    "report_manifest_hash": report_manifest_hash,
                },
                constraints={"managed_fund_holding_batch": True},
            )
            self.agent_os.run_store.create_run(
                request,
                "fund_holding_research",
                run_id=batch_id,
            )
            now = utc_now_iso()
            state: dict[str, Any] = {
                "batch_id": batch_id,
                "request_id": request.request_id,
                "source_run_id": source_run_id,
                "source_artifact_id": frozen["source_artifact_id"],
                "fund_bundle_id": fund_bundle_id,
                "fund_bundle_manifest_hash": frozen.get("fund_bundle_manifest_hash"),
                "fund_code": frozen["fund_code"],
                "fund_name": frozen["fund_name"],
                "fund_type": frozen.get("fund_type"),
                "profile": normalized_profile,
                "top_n": int(frozen["top_n"]),
                "as_of_date": normalized_as_of_date,
                "pin_set_hash": normalized_pin_set_hash,
                "report_manifest_id": (report_manifest or {}).get("manifest_id"),
                "report_manifest_hash": report_manifest_hash,
                "bundle_manifest_hashes": bundle_manifest_hashes,
                "_report_data_manifest": report_manifest,
                "status": "running",
                "concurrency": self.max_concurrency,
                "llm_concurrency": self.llm_max_concurrency,
                "max_auto_retries": self.max_auto_retries,
                "holding_source": frozen["holding_source"],
                "is_fund_of_funds": bool(frozen.get("is_fund_of_funds")),
                "disclosure_date": frozen.get("disclosure_date"),
                "disclosure_age_days": frozen.get("disclosure_age_days"),
                "stale_level": frozen.get("stale_level") or "unknown",
                "cancel_requested": False,
                "source_data_gap": list(frozen.get("data_gap") or []),
                "data_gap": list(frozen.get("data_gap") or []),
                "holdings": [],
                "counts": {},
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            self._externalize_batch_manifest(state)
            for holding in list(frozen.get("holdings") or []):
                item = {
                    **dict(holding),
                    "child_run_id": None,
                    "attempt_run_ids": [],
                    "report_available": False,
                    "retry_count": 0,
                    "data_gap": [],
                    "error": None,
                    "started_at": None,
                    "completed_at": None,
                }
                if item.get("supported"):
                    cached = reusable.get(str(item["symbol"]))
                    if cached and cached.get("run_id"):
                        child_run_id = str(cached["run_id"])
                        item["child_run_id"] = child_run_id
                        item["attempt_run_ids"] = [child_run_id]
                        item["status"] = "completed"
                        item["report_available"] = True
                        item["canonical_reused"] = True
                        item["canonical_artifact_id"] = cached.get("artifact_id")
                        item["canonical_content_hash"] = cached.get("content_hash")
                        item["confidence"] = cached.get("confidence")
                        item["completed_at"] = now
                    elif selected is not None and str(item["symbol"]) not in selected:
                        item["status"] = "failed"
                        item["failure_reason_code"] = "not_selected_for_retry"
                        item["canonical_reused"] = False
                        item["data_gap"] = ["not_selected_for_retry"]
                        item["error"] = "该节点未包含在本次手动重试范围内"
                        item["completed_at"] = now
                    else:
                        child_run_id = self._prepare_child(state, item)
                        item["child_run_id"] = child_run_id
                        item["attempt_run_ids"] = [child_run_id]
                        item["status"] = "queued"
                        item["canonical_reused"] = False
                else:
                    item["status"] = "unsupported"
                    item["data_gap"] = ["holding_market_not_supported"]
                state["holdings"].append(item)
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_batch_created")
            for item in state["holdings"]:
                if item["status"] == "queued":
                    self._submit_item(batch_id, str(item["symbol"]), str(item["child_run_id"]))
            return self._public(state)

    def list_batches(
        self,
        *,
        source_run_id: str | None = None,
        fund_code: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for root in self._batch_roots():
            state = self._read_batch_file(root)
            if not isinstance(state, dict):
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
        if not isinstance(state, dict):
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
            "request": read_json(self._batch_root(batch_id) / "request.json"),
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
                content = dict(row.get("content") or {})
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
                row["risk_flags"] = list(
                    dict.fromkeys(
                        [
                            *list(row.get("risk_flags") or []),
                            "fund_report_parent_dependency_invalidated",
                        ]
                    )
                )
        return {
            "run_id": batch_id,
            "mode": "fund_holding_batch",
            "status": public_state.get("status"),
            "turn": None,
            "artifacts": artifact_rows,
        }

    def history_row(self, batch_id: str) -> dict[str, Any]:
        state = self._read_batch_file(self._batch_root(batch_id))
        if not isinstance(state, dict):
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
                for item in public_state.get("holdings") or []
                if item.get("child_run_id")
            ],
            "child_run_count": counts.get("supported", 0),
            "task_type": "fund_holding_research",
            "execution_mode": "batch",
        }

    def metrics(self, batch_id: str, **scope) -> dict[str, Any]:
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
            "node_status_counts": dict(Counter(item["status"] for item in state["holdings"])),
            "event_type_counts": {},
            "graph_event_counts": {},
        }

    @staticmethod
    def _duration_seconds(state: dict[str, Any]) -> float:
        started = str(state.get("created_at") or "").strip()
        finished = str(
            state.get("completed_at")
            or state.get("updated_at")
            or ""
        ).strip()
        if not started or not finished:
            return 0.0
        try:
            start_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
            finish_dt = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return round(max((finish_dt - start_dt).total_seconds(), 0.0), 3)

    def steps(self, batch_id: str, **scope) -> dict[str, Any]:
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

    def trace(self, batch_id: str, **scope) -> dict[str, Any]:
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

    def cancel(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        running_ids: list[str] = []
        with self._lock:
            state = self._load_batch(batch_id, user_id=user_id, tenant_id=tenant_id)
            state["cancel_requested"] = True
            for item in state["holdings"]:
                if item["status"] == "queued":
                    item["status"] = "cancelled"
                    item["completed_at"] = utc_now_iso()
                    future = self._futures.get(self._future_key(batch_id, item["symbol"], item.get("child_run_id")))
                    if future is not None:
                        future.cancel()
                elif item["status"] == "running" and item.get("child_run_id"):
                    running_ids.append(str(item["child_run_id"]))
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_batch_cancel_requested")
        for child_run_id in running_ids:
            try:
                self.run_service.cancel(
                    child_run_id,
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
            except Exception as exc:  # noqa: BLE001 - Each child must receive its own cancellation request.
                record_runtime_failure("holdings.cancel_child", exc)
        return self.detail(batch_id, user_id=user_id, tenant_id=tenant_id)

    def retry(
        self,
        batch_id: str,
        *,
        symbols: Iterable[str] | None = None,
        include_cancelled: bool = False,
        force: bool = False,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        selected = {str(symbol).strip() for symbol in (symbols or []) if str(symbol).strip()}
        scheduled: list[tuple[str, str]] = []
        with self._lock:
            state = self._load_batch(batch_id, user_id=user_id, tenant_id=tenant_id)
            frozen_manifest = self._manifest_for_state(state)
            if isinstance(frozen_manifest, dict):
                self._trusted_fund_manifest(
                    frozen_manifest,
                    fund_code=str(state.get("fund_code") or ""),
                    symbols=self._supported_symbols(state),
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
            allowed = {"failed"} | ({"cancelled"} if include_cancelled else set())
            if force:
                allowed.update({"completed", "completed_partial", "cancelled"})
            for item in state["holdings"]:
                if item["status"] not in allowed or (selected and item["symbol"] not in selected):
                    continue
                child_run_id = self._prepare_child(state, item)
                if item["status"] == "failed":
                    item.setdefault("retry_history", []).append({
                        "child_run_id": item["child_run_id"],
                        "failure_reason_code": item.pop("failure_reason_code", "holding_stock_report_failed"),
                    })
                item["child_run_id"] = child_run_id
                item.setdefault("attempt_run_ids", []).append(child_run_id)
                item["status"] = "queued"
                item["report_available"] = False
                item["retry_count"] = 0
                item["data_gap"] = []
                item["error"] = None
                item["started_at"] = None
                item["completed_at"] = None
                scheduled.append((str(item["symbol"]), child_run_id))
            if not scheduled:
                raise FundHoldingBatchConflict(
                    "没有符合重试条件的终态持仓报告"
                )
            # A persisted batch may have been created under an older worker
            # limit. Retries use the current service pool, so keep the public
            # batch contract aligned with the concurrency actually enforced.
            state["concurrency"] = self.max_concurrency
            state["max_auto_retries"] = self.max_auto_retries
            state["cancel_requested"] = False
            state["status"] = "running"
            state["completed_at"] = None
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_batch_retry_started")
            for symbol, child_run_id in scheduled:
                self._submit_item(batch_id, symbol, child_run_id)
            return self._public(state)

    def build_pdf_zip(
        self,
        batch_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> tuple[bytes, str, int]:
        state = self._public_delivery_state(
            self._load_batch(batch_id, user_id=user_id, tenant_id=tenant_id),
            user_id=user_id,
            tenant_id=tenant_id,
            force_verify=True,
        )
        deliverable = [
            item
            for item in state["holdings"]
            if item.get("report_available") and item.get("child_run_id")
        ]
        if not deliverable:
            raise FundHoldingReportsUnavailable("该批次没有可交付的股票报告")
        buffer = BytesIO()
        included = 0
        zip_errors: list[str] = []
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for item in deliverable:
                try:
                    payload = self.run_service.artifacts(
                        str(item["child_run_id"]),
                        artifact_type=None,
                        status="active",
                        user_id=user_id,
                        tenant_id=tenant_id,
                    )
                    payload = localize_public_error_fields(payload)
                    rendered = render_uzi_native_html(
                        list(payload.get("artifacts") or []),
                        run_id=str(item["child_run_id"]),
                    )
                    pdf = render_uzi_native_pdf(rendered.html)
                    filename = self._report_filename(item)
                    archive.writestr(filename, pdf)
                    included += 1
                except Exception as exc:  # noqa: BLE001 - One PDF failure is listed separately in the archive.
                    record_runtime_failure("holdings.export_pdf", exc)
                    zip_errors.append(f"{item['symbol']} {item['name']}：PDF 打包失败")
            archive.writestr("README.txt", self._zip_readme(state, included=included, zip_errors=zip_errors))
        if included == 0:
            raise FundHoldingReportsUnavailable("所有可交付报告的 PDF 渲染均失败")
        filename = f"fund-{state['fund_code']}-holding-reports-{state['profile']}.zip"
        return buffer.getvalue(), filename, included

    def is_batch(self, run_id: str) -> bool:
        try:
            return (self.agent_os.run_store.load_run_paths(run_id).root / _BATCH_FILE).is_file()
        except FileNotFoundError:
            return False

    def is_hidden_child(self, run_id: str) -> bool:
        try:
            request = read_json(self.agent_os.run_store.load_run_paths(run_id).root / "request.json")
        except FileNotFoundError:
            return False
        constraints = request.get("constraints") if isinstance(request, dict) else None
        return isinstance(constraints, dict) and constraints.get("fund_holding_report_child") is True

    def require_child_report_lineage(
        self,
        child_run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        """Block direct child delivery after its parent fund input is revoked."""

        request = read_json(
            self.agent_os.run_store.load_run_paths(child_run_id).root / "request.json"
        ) or {}
        constraints = request.get("constraints") if isinstance(request, dict) else {}
        parent_batch_id = str(
            (constraints or {}).get("parent_batch_id") or ""
        ).strip()
        if not parent_batch_id:
            raise FundHoldingReportsUnavailable("持仓股票报告缺少父批次引用")
        state = self._load_batch(
            parent_batch_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        if self._has_fund_report_lineage() and not self._has_manifest(state):
            raise FundHoldingReportsUnavailable(
                "持仓股票报告缺少可验证的父基金冻结 manifest"
            )
        public_state = self._public_delivery_state(
            state,
            user_id=user_id,
            tenant_id=tenant_id,
            force_verify=True,
        )
        if public_state.get("report_manifest_status") == "invalidated":
            raise FundHoldingReportsUnavailable(
                "父基金 PIT Bundle 或冻结报告 manifest 已失效"
            )

    def _prepare_child(self, state: dict[str, Any], item: dict[str, Any]) -> str:
        verified_pins = self._assert_deployed_manifest_pins(state)
        child_run_id = generate_ulid()
        attempt = len(item.get("attempt_run_ids") or []) + 1
        parent_request = read_json(
            self.agent_os.run_store.load_run_paths(state["batch_id"]).root / "request.json"
        ) or {}
        slots: dict[str, Any] = {"symbols": [item["symbol"]]}
        constraints: dict[str, Any] = {
            **verified_pins,
            "research_profile": state["profile"],
            "fund_holding_report_child": True,
            "canonical_uzi_analysis": True,
            "analysis_as_of_date": state.get("as_of_date"),
            "strategy_pin_set_hash": state.get("pin_set_hash"),
            "parent_batch_id": state["batch_id"],
            "hidden_from_history": True,
        }
        frozen_manifest = self._manifest_for_state(state)
        if isinstance(frozen_manifest, dict):
            slots.update(slots_for_manifest(frozen_manifest, symbols=[str(item["symbol"])]))
            constraints.update(
                {
                    "data_source_mode": "bundle_only",
                    "report_manifest_id": frozen_manifest.get("manifest_id"),
                    "report_manifest_hash": frozen_manifest.get("manifest_hash"),
                    "market_data_bundle_manifest_hash": (
                        state.get("bundle_manifest_hashes") or {}
                    ).get(str(item["symbol"])),
                }
            )
        request = RequestEnvelope(
            intent="stock_check",
            user_query=f"分析A股 {item['symbol']} {item['name']}，生成可审计的UZI股票研究报告。",
            thread_id=f"holding:{state['batch_id']}:{item['symbol']}:{attempt}",
            user_id=parent_request.get("user_id"),
            tenant_id=parent_request.get("tenant_id"),
            slots=slots,
            constraints=constraints,
        )
        self.agent_os.prepare_run(request, run_id=child_run_id, intent="stock_check")
        return child_run_id

    def _assert_deployed_manifest_pins(self, state: dict[str, Any]) -> dict[str, Any]:
        manifest = self._manifest_for_state(state)
        pins = dict(manifest.get("workflow_pins") or {}) if isinstance(manifest, dict) else {}
        if not all(pins.get(key) for key in ("workflow_commit", "model_id", "prompt_hash")):
            # Legacy manifests did not pin the complete execution identity.
            # Preserve compatibility without claiming an exact pinned replay.
            return {}
        from research_system.strategies.runtime_pins import deployed_workflow_pins

        deployed = deployed_workflow_pins(self.settings)
        mismatches = [key for key, value in deployed.items() if key in pins and pins[key] != value]
        if pins.get("research_profile") and pins["research_profile"] != state.get("profile"):
            mismatches.append("research_profile")
        if mismatches:
            raise ReportInputError(
                "report_workflow_version_mismatch",
                "冻结报告执行版本与当前部署不一致（" + "、".join(mismatches)
                + "）；请使用对应运行环境，或新建修订任务，不能原地换模型恢复。",
            )
        return {key: pins[key] for key in (*deployed, "research_profile") if key in pins}

    def _holding_input_preflight(self, state: dict[str, Any], symbol: str) -> dict[str, Any] | None:
        from research_system.market_data.research_readiness import (
            report_start_preflight,
        )

        manifest = self._manifest_for_state(state)
        if not isinstance(manifest, dict):
            return None
        preflight = dict(manifest.get("input_preflight") or {})
        return next((report_start_preflight(row) for row in preflight.get("stocks") or []
                     if isinstance(row, dict) and str(row.get("symbol") or "").split(".")[0] == symbol.split(".")[0]), None)

    def _submit_item(self, batch_id: str, symbol: str, child_run_id: str) -> None:
        if self._closed:
            return
        key = self._future_key(batch_id, symbol, child_run_id)
        if key in self._futures and not self._futures[key].done():
            return
        future = self._executor.submit(self._execute_item, batch_id, symbol, child_run_id)
        self._futures[key] = future
        future.add_done_callback(lambda _future, current=key: self._forget_future(current))

    def _execute_item(self, batch_id: str, symbol: str, child_run_id: str) -> None:
        with self._lock:
            try:
                state = self._load_batch(batch_id)
            except FundHoldingBatchNotFound:
                return
            item = self._item(state, symbol=symbol, child_run_id=child_run_id)
            if item is None or item["status"] not in {"queued", "running"}:
                return
            if (
                self._has_manifest(state)
                and self.report_input_service is None
            ):
                # API construction binds the strategy database after this
                # coordinator. Leave the persisted child pending until
                # AgentOSRunService.bind_report_inputs explicitly resumes it.
                return
            if state.get("cancel_requested") and item["status"] in {"queued", "running"}:
                item["status"] = "cancelled"
                item["completed_at"] = utc_now_iso()
                self._refresh_parent_status(state)
                self._write_batch(state, event_type="fund_holding_child_cancelled")
                return
            try:
                preflight = self._holding_input_preflight(state, symbol)
            except ReportInputError as exc:
                item.update({
                    "status": "failed", "report_available": False, "completed_at": utc_now_iso(),
                    "error": str(exc), "data_gap": [exc.code], "failure_reason_code": exc.code,
                    "recovery": {"schema_version": "uzi-recovery-v1", "kind": "input_integrity",
                                 "action": "restore_frozen_input", "retryable": False, "manual_retryable": False,
                                 "dimensions": [], "stages": ["report_input"],
                                 "input_hash": state.get("_report_data_manifest_content_hash") or "",
                                 "reason_codes": [exc.code]},
                })
                self._refresh_parent_status(state)
                self._write_batch(state, event_type="fund_holding_input_integrity_failed")
                return
            if preflight is not None:
                # Keep diagnostics visible, including old recorded hard-gate
                # decisions, without mutating the frozen input artifact.
                item["input_preflight"] = preflight
            if preflight is not None and preflight.get("can_start_analysis") is False:
                from domain_packs.finance_ashare.subagents.uzi_recovery import (
                    content_hash,
                )

                blockers = list(preflight.get("input_blockers") or [])
                reasons = [str(row.get("reason_code") or "frozen_input_invalid") for row in blockers]
                dimensions = sorted({str(row.get("dimension") or row.get("dim") or "") for row in blockers} - {""})
                item.update({
                    "status": "failed", "report_available": False, "completed_at": utc_now_iso(),
                    "data_gap": ["input_preflight_blocked", *dimensions],
                    "failure_reason_code": reasons[0] if reasons else "input_preflight_blocked",
                    "error": "冻结报告输入不可安全读取，请修复输入引用：" + "、".join(reasons),
                    "input_preflight": preflight,
                    "recovery": {"schema_version": "uzi-recovery-v1", "kind": "input_integrity", "action": "restore_frozen_input",
                                 "retryable": False, "manual_retryable": False, "dimensions": dimensions,
                                 "stages": ["report_input"], "input_hash": content_hash(preflight),
                                 "reason_codes": ["input_preflight_blocked"]},
                })
                self._refresh_parent_status(state)
                self._write_batch(state, event_type="fund_holding_input_preflight_blocked")
                return
            item["status"] = "running"
            item["started_at"] = item.get("started_at") or utc_now_iso()
            retry_count = max(0, int(item.get("retry_count") or 0))
            max_auto_retries = max(
                0,
                int(state.get("max_auto_retries", self.max_auto_retries)),
            )
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_child_started")

        final_status = "failed"
        report_available = False
        data_gap: list[str] = []
        error: str | None = None
        failure_reason_code: str | None = None
        terminal_detail: dict[str, Any] = {}
        recovery_override: dict[str, Any] | None = None
        try:
            self._assert_deployed_manifest_pins(state)
            request_payload = read_json(self.agent_os.run_store.load_run_paths(child_run_id).root / "request.json")
            request = RequestEnvelope.model_validate(request_payload or {})
            report_inputs = self.report_input_service
            if report_inputs is not None:
                # Re-cross the DB trust boundary immediately before every
                # first execution or resumed attempt.  Parent-fund revocation
                # therefore blocks the child even if its request file was
                # prepared while the manifest was still valid.
                request = report_inputs.freeze_request(request)
            seen_recovery_states: set[tuple[Any, ...]] = set()
            while True:
                detail = self.agent_os.inspect_run(child_run_id)
                mode = str(detail.get("mode") or "")
                current = self._detail_status(detail)
                retry_budget_exhausted = retry_count >= max_auto_retries and (
                    current in _RECOVERABLE_RUN_STATUSES
                    or (mode == "pending" and retry_count > 0)
                )
                if retry_budget_exhausted:
                    terminal_detail = detail
                    report_available, data_gap = self._report_state(detail)
                    final_status = "failed"
                    data_gap = list(
                        dict.fromkeys(
                            [*data_gap, "holding_stock_report_retry_exhausted"]
                        )
                    )
                    error = (
                        "持仓股票报告自动恢复已达到上限"
                        f"（{max_auto_retries} 次），请检查数据缺口后手动重试。"
                    )
                    break
                if mode == "pending":
                    self.agent_os.handle_request(request, run_id=child_run_id)
                elif current in _RECOVERABLE_RUN_STATUSES:
                    recovery = self._recovery_decision(detail)
                    if not recovery["retryable"]:
                        terminal_detail = detail
                        final_status = current
                        report_available, data_gap = self._report_state(detail)
                        break
                    self.agent_os.resume(child_run_id)
                elif current != "completed":
                    break
                detail = self.agent_os.inspect_run(child_run_id)
                terminal_detail = detail
                final_status = self._detail_status(detail) or "failed"
                report_available, data_gap = self._report_state(detail)
                if report_available and final_status in {"completed", "completed_partial"}:
                    break
                if final_status not in _RECOVERABLE_RUN_STATUSES:
                    break
                recovery = self._recovery_decision(detail)
                if not recovery["retryable"]:
                    break
                if retry_count >= max_auto_retries:
                    final_status = "failed"
                    data_gap = list(
                        dict.fromkeys(
                            [*data_gap, "holding_stock_report_retry_exhausted"]
                        )
                    )
                    error = (
                        "持仓股票报告自动恢复已达到上限"
                        f"（{max_auto_retries} 次），请检查数据缺口后手动重试。"
                    )
                    break
                recovery_state = self._recovery_fingerprint(detail)
                if recovery_state in seen_recovery_states:
                    break
                seen_recovery_states.add(recovery_state)
                retry_count += 1
                with self._lock:
                    state = self._load_batch(batch_id)
                    item = self._item(state, symbol=symbol, child_run_id=child_run_id)
                    if item is None or state.get("cancel_requested"):
                        break
                    item["retry_count"] = retry_count
                    item.setdefault("retry_history", []).append({
                        "child_run_id": child_run_id, "retry_count": retry_count,
                        "failure_reason_code": self._failure_reason_code(detail, recovery),
                    })
                    self._write_batch(state, event_type="fund_holding_child_auto_retry")
        except Exception as exc:  # noqa: BLE001 - Each holding worker owns its terminal batch item.
            record_runtime_failure("holdings.execute_child", exc)
            failure_reason_code = (
                "timeout" if isinstance(exc, TimeoutError) else getattr(exc, "code", None) or type(exc).__name__
            )
            if failure_reason_code == "report_workflow_version_mismatch":
                from domain_packs.finance_ashare.subagents.uzi_recovery import (
                    content_hash,
                )

                recovery_override = {
                    "schema_version": "uzi-recovery-v1", "kind": "version_mismatch", "action": "restore_pinned_environment",
                    "retryable": False, "manual_retryable": False, "dimensions": [], "stages": ["report_input"],
                    "input_hash": content_hash((self._manifest_for_state(state) or {}).get("workflow_pins")),
                    "reason_codes": ["report_workflow_version_mismatch"],
                }
            # The graph may have committed both delivery artifacts before a
            # response/synthesis post-processing step failed.  Reconcile from
            # the durable ArtifactBoard so a usable stock report is not
            # discarded merely because the outer response could not finalize.
            final_status = "failed"
            if not isinstance(exc, ReportInputError):
                try:
                    terminal_detail = self.agent_os.inspect_run(child_run_id)
                    complete, gaps = self._report_state(terminal_detail)
                    snapshot = terminal_detail.get("snapshot")
                    graph_complete = snapshot is not None and snapshot.get("status") == "completed"
                    if complete and (graph_complete or self._detail_status(terminal_detail) == "completed"):
                        final_status = "completed"
                        report_available = True
                        data_gap = gaps
                        error = None
                except (OSError, KeyError, ValueError) as read_error:
                    # Missing or unreadable committed state cannot supersede the worker failure.
                    record_runtime_failure("holdings.reconcile_child", read_error)
            if final_status == "failed":
                error = localize_runtime_error(exc, fallback="持仓股票报告执行失败，请稍后重试。")
                data_gap = ["holding_stock_report_execution_failed"]

        if not report_available and error is None:
            error = self._terminal_report_error(terminal_detail, final_status)

        with self._lock:
            try:
                state = self._load_batch(batch_id)
            except FundHoldingBatchNotFound:
                return
            item = self._item(state, symbol=symbol, child_run_id=child_run_id)
            if item is None:
                return
            item["retry_count"] = retry_count
            item["recovery"] = recovery_override or self._recovery_decision(terminal_detail)
            item["report_available"] = report_available
            item["data_gap"] = list(dict.fromkeys(data_gap))
            item["error"] = error
            if report_available and final_status in {"completed", "completed_partial"}:
                item["status"] = "completed"
                item["error"] = None
            elif final_status == "cancelled" or (state.get("cancel_requested") and not report_available):
                item["status"] = "cancelled"
            else:
                item["status"] = "failed"
                item["failure_reason_code"] = failure_reason_code or self._failure_reason_code(
                    terminal_detail, item["recovery"]
                )
                item["error"] = item["error"] or f"子运行以 {final_status} 状态结束，未生成完整报告"
            item["completed_at"] = utc_now_iso()
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_child_finished")

    def _recover_batches(self) -> None:
        for root in self._batch_roots():
            state = self._read_batch_file(root)
            if not isinstance(state, dict) or state.get("status") not in {"running"}:
                continue
            if (
                self._has_manifest(state)
                and self.report_input_service is None
            ):
                # DB-backed manifests require a live loader before any child
                # can be resumed. Legacy batches without a manifest keep their
                # historical standalone recovery behaviour.
                continue
            for item in state.get("holdings") or []:
                if item.get("status") in {"queued", "running"} and item.get("child_run_id"):
                    retry_count = max(0, int(item.get("retry_count") or 0))
                    max_auto_retries = max(
                        0,
                        int(state.get("max_auto_retries", self.max_auto_retries)),
                    )
                    if retry_count > 0 and retry_count >= max_auto_retries:
                        # Reconcile exhausted legacy retry storms before they
                        # enter the executor queue. This is intentionally
                        # synchronous and bounded: _execute_item exits before
                        # another provider call when the persisted budget is
                        # already exhausted.
                        self._execute_item(
                            root.name,
                            str(item["symbol"]),
                            str(item["child_run_id"]),
                        )
                    else:
                        self._submit_item(
                            root.name,
                            str(item["symbol"]),
                            str(item["child_run_id"]),
                        )

    def _refresh_parent_status(self, state: dict[str, Any]) -> None:
        items = list(state.get("holdings") or [])
        status_counts = Counter(str(item.get("status") or "") for item in items)
        deliverable = sum(
            1
            for item in items
            if item.get("report_available") and item.get("status") in _DELIVERABLE_ITEM_STATUSES
        )
        supported = sum(1 for item in items if item.get("supported"))
        counts = {
            "total": len(items),
            "supported": supported,
            "queued": status_counts.get("queued", 0),
            "running": status_counts.get("running", 0),
            "deliverable": deliverable,
            "failed": status_counts.get("failed", 0),
            "cancelled": status_counts.get("cancelled", 0),
            "unsupported": status_counts.get("unsupported", 0),
        }
        state["counts"] = counts
        gaps = list(state.get("source_data_gap") or [])
        if counts["unsupported"]:
            gaps.append("unsupported_holding_market")
        if any(item.get("status") == "completed_partial" for item in items):
            gaps.append("holding_child_report_data_gap")
        active = counts["queued"] + counts["running"]
        if active:
            state["status"] = "running"
            state["completed_at"] = None
        elif state.get("cancel_requested") and counts["cancelled"]:
            state["status"] = "completed_partial"
            gaps.append("holding_batch_cancelled")
        elif supported == 0:
            state["status"] = "completed_partial"
        elif deliverable == supported and not gaps and all(item.get("status") == "completed" for item in items if item.get("supported")):
            state["status"] = "completed"
        elif deliverable > 0:
            state["status"] = "completed_partial"
            gaps.append("holding_child_reports_incomplete")
        elif counts["failed"] == supported:
            state["status"] = "failed"
            gaps.append("all_holding_stock_reports_failed")
        else:
            state["status"] = "completed_partial"
            gaps.append("holding_child_reports_incomplete")
        if state["status"] != "running":
            state["completed_at"] = state.get("completed_at") or utc_now_iso()
        state["data_gap"] = list(dict.fromkeys(gaps))

    def _write_batch(self, state: dict[str, Any], *, event_type: str) -> None:
        self._externalize_batch_manifest(state)
        state["updated_at"] = utc_now_iso()
        root = self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root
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
        board = ArtifactBoard(root / "artifact_board.jsonl")
        previous = board.list_artifacts(
            thread_id=None,
            artifact_type="fund_holding_report_batch",
            status="active",
        )
        artifact_content = {
            key: value
            for key, value in state.items()
            if key not in {"request_id", "source_data_gap"} and not key.startswith("_report_data_manifest")
        }
        board.add(
            ArtifactRecord(
                artifact_type="fund_holding_report_batch",
                run_id=state["batch_id"],
                thread_id=f"batch:{state['batch_id']}",
                request_id=state["request_id"],
                user_id=(read_json(root / "request.json") or {}).get("user_id"),
                tenant_id=(read_json(root / "request.json") or {}).get("tenant_id"),
                producer=ArtifactProducer(
                    executor="fund_holding_report_coordinator",
                    capability="finance.fund.holding_reports",
                    node_id="fund-holding-report-batch",
                    domain_id="finance_ashare",
                ),
                content=artifact_content,
                source_refs=[
                    {
                        "type": "fund_snapshot_artifact" if state.get("source_run_id") else "market_data_bundle",
                        "id": state["source_artifact_id"] if state.get("source_run_id") else state.get("fund_bundle_id"),
                        "locator": state.get("source_run_id") or state.get("fund_bundle_id"),
                    }
                ],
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
        # Publish the batch snapshot last so readers never observe a terminal
        # state before its Artifact and terminal SSE event are durable.
        write_json(root / _BATCH_FILE, state)

    def _report_state(self, detail: dict[str, Any]) -> tuple[bool, list[str]]:
        active = [
            row
            for row in list(detail.get("artifacts") or [])
            if isinstance(row, dict) and str(row.get("status") or "active") == "active"
        ]
        native = next(
            (row for row in reversed(active) if row.get("artifact_type") == "uzi_native_analysis"),
            None,
        )
        report = next(
            (row for row in reversed(active) if row.get("artifact_type") == "research_report"),
            None,
        )
        gaps: list[str] = []
        for row in active:
            if row.get("artifact_type") not in {"uzi_native_analysis", "research_report"}:
                continue
            gaps.extend(str(item) for item in list(row.get("risk_flags") or []) if str(item).strip())
            content = row.get("content") if isinstance(row.get("content"), dict) else {}
            gaps.extend(str(item) for item in list(content.get("data_gap") or []) if str(item).strip())
            if row.get("artifact_type") == "uzi_native_analysis":
                for result in list(content.get("results") or []):
                    if not isinstance(result, dict):
                        continue
                    gaps.extend(
                        str(issue.get("issue") or issue.get("dim") or "uzi_self_review_issue")
                        for issue in list((result.get("self_review") or {}).get("issues") or [])
                        if isinstance(issue, dict) and issue.get("severity") in {"critical", "warning"}
                    )
        native_content = native.get("content") if isinstance(native, dict) and isinstance(native.get("content"), dict) else {}
        report_content = report.get("content") if isinstance(report, dict) and isinstance(report.get("content"), dict) else {}
        native_id = str(native.get("artifact_id") or "") if isinstance(native, dict) else ""
        available = bool(
            native
            and report
            and native_content.get("report_allowed") is True
            and int(native_content.get("critical_count") or 0) == 0
            and report_content.get("report_allowed") is True
            and int(report_content.get("critical_count") or 0) == 0
            and str(report_content.get("native_analysis_artifact_id") or "") == native_id
        )
        if native is None:
            gaps.append("uzi_native_analysis_missing")
        elif native_content.get("report_allowed") is not True or int(native_content.get("critical_count") or 0):
            gaps.append("uzi_critical_quality_gate_blocked")
        if report is None:
            gaps.append("uzi_native_research_report_missing")
        return available, list(dict.fromkeys(gaps))

    @staticmethod
    def _terminal_report_error(detail: dict[str, Any], final_status: str) -> str:
        """Expose every UZI critical and suggested fix instead of a generic gate label."""

        artifacts = [
            row
            for row in list(detail.get("artifacts") or [])
            if isinstance(row, dict) and str(row.get("status") or "active") == "active"
        ]
        native = next(
            (row for row in reversed(artifacts) if row.get("artifact_type") == "uzi_native_analysis"),
            None,
        )
        content = (
            native.get("content")
            if isinstance(native, dict) and isinstance(native.get("content"), dict)
            else {}
        )
        issue_rows = [
            issue
            for result in list(content.get("results") or [])
            if isinstance(result, dict)
            for issue in list((result.get("self_review") or {}).get("issues") or [])
            if isinstance(issue, dict) and str(issue.get("severity") or "").lower() == "critical"
        ]
        terminal_agent_failure = any(
            str(issue.get("dim") or "") == "agent_analysis"
            and str(issue.get("evidence") or "")
            in {"llm_transport_timeout", "llm_provider_unavailable"}
            for issue in issue_rows
        )
        critical_rows: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        has_non_agent_critical = False
        has_transport_timeout = False
        has_provider_unavailable = False
        for issue in issue_rows:
            dimension = str(issue.get("dim") or "")
            failure_kind = str(issue.get("evidence") or "")
            raw_issue = str(issue.get("issue") or "")
            if terminal_agent_failure and (
                (
                    dimension == "agent_analysis"
                    and (
                        failure_kind in {"file not found", "agent_reviewed!=true"}
                        or "agent_analysis.json 不存在" in raw_issue
                        or "Agent 分析缺失或未确认" in raw_issue
                    )
                )
                or (
                    dimension == "qualitative_deep_dive"
                    and "not_requested" in failure_kind
                )
            ):
                continue
            issue_text = FundHoldingReportService._public_gate_text(
                issue.get("issue"),
                "未说明的质量缺口",
            )
            suggested_fix = FundHoldingReportService._public_gate_text(
                issue.get("suggested_fix"),
                "",
            )
            has_non_agent_critical = has_non_agent_critical or dimension != "agent_analysis"
            if failure_kind == "llm_transport_timeout":
                has_transport_timeout = True
                suggested_fix = "模型服务响应超时；请稍后仅重试此项，系统会按当前研究档位重新生成结构化分析"
            elif failure_kind == "llm_provider_unavailable":
                has_provider_unavailable = True
                suggested_fix = "模型上游服务暂时不可用；系统已完成短退避重试，可稍后仅重试此项"
            elif dimension == "agent_analysis" and "可以忽略" in suggested_fix:
                suggested_fix = "在 Agent OS 中完成结构化 Agent 分析后重算与自审，不允许忽略该 critical"
            elif "run.py" in suggested_fix or "fetch_X" in suggested_fix:
                suggested_fix = "先在数据中心补齐缺失维度并冻结新 Bundle，再生成报告修订；冻结报告不联网补采"
            elif "stage2" in suggested_fix:
                suggested_fix = "通过 Agent OS 重新合成并执行 UZI 质量自审"
            key = (issue_text, suggested_fix)
            if key not in seen:
                seen.add(key)
                critical_rows.append(key)

        if critical_rows:
            details = "；".join(
                f"{issue}（建议：{suggested_fix}）" if suggested_fix else issue
                for issue, suggested_fix in critical_rows
            )
            if has_transport_timeout and not has_non_agent_critical:
                return f"UZI 质量门未通过：{details}。模型请求已超时，可稍后仅重试此项。"
            if has_provider_unavailable and not has_non_agent_critical:
                return f"UZI 质量门未通过：{details}。模型上游暂时不可用，可稍后仅重试此项。"
            return f"UZI 质量门未通过：{details}。输入缺口需先在数据中心补齐并冻结新 Bundle；模型或内容错误可仅重试此项。"
        if final_status == "gated":
            return "UZI 质量门未通过，但子运行未返回具体 critical；请打开“证据”查看运行事件后仅重试此项。"
        return f"子运行以 {final_status} 状态结束，未生成完整报告"

    @staticmethod
    def _public_gate_text(value: Any, fallback: str) -> str:
        text = " ".join(str(value or "").split()).strip() or fallback
        # The UI must retain the business reason without treating an exception
        # class name as a raw stack-trace diagnostic and hiding the whole gate.
        return re.sub(r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b", "运行异常", text)

    @staticmethod
    def _failure_reason_code(detail: dict[str, Any], recovery: dict[str, Any]) -> str:
        kind = recovery["kind"]
        if kind == "deadline_exceeded" or FundHoldingReportService._detail_status(detail) == "timed_out":
            return "timeout"
        for record in recovery.get("failure_records", ()):
            if record.get("kind"):
                return record["kind"]
        if kind == "complete":
            return "holding_stock_report_incomplete"
        return kind if kind != "unknown" else "holding_stock_report_failed"

    @staticmethod
    def _recovery_decision(detail: dict[str, Any]) -> dict[str, Any]:
        from domain_packs.finance_ashare.subagents.uzi_recovery import native_recovery

        native = next((row for row in reversed(list(detail.get("artifacts") or []))
                       if isinstance(row, dict) and row.get("artifact_type") == "uzi_native_analysis"
                       and row.get("status", "active") == "active"), {})
        content = native.get("content") if isinstance(native.get("content"), dict) else {}
        return native_recovery(content, run_status=FundHoldingReportService._detail_status(detail))

    @staticmethod
    def _recovery_fingerprint(detail: dict[str, Any]) -> tuple[Any, ...]:
        """Describe durable recovery progress without timestamps or counters.

        A repeated fingerprint means the same suggested fixes, artifacts and
        self-review issues were observed after a resume.  This terminates only
        because no new recovery action is available, never because an
        arbitrary round limit was reached.
        """

        artifacts = [
            row
            for row in list(detail.get("artifacts") or [])
            if isinstance(row, dict) and str(row.get("status") or "active") == "active"
        ]
        native = next(
            (row for row in reversed(artifacts) if row.get("artifact_type") == "uzi_native_analysis"),
            {},
        )
        content = native.get("content") if isinstance(native.get("content"), dict) else {}
        issues = [
            issue
            for result in list(content.get("results") or [])
            if isinstance(result, dict)
            for issue in list((result.get("self_review") or {}).get("issues") or [])
            if isinstance(issue, dict)
        ]
        from domain_packs.finance_ashare.subagents.uzi_recovery import (
            recovery_content_hash,
            recovery_issue_signature,
        )

        artifact_signature = sorted(
            (
                str(row.get("artifact_type") or ""),
                recovery_content_hash(row["content"]) if isinstance(row.get("content"), dict)
                else str(row.get("content_hash") or ""),
                str(row.get("status") or "active"),
            )
            for row in artifacts
        )
        return (
            FundHoldingReportService._detail_status(detail),
            tuple(artifact_signature),
            recovery_issue_signature(issues),
        )

    def _find_existing(self, **criteria) -> dict[str, Any] | None:
        user_id = criteria.pop("user_id", None)
        tenant_id = criteria.pop("tenant_id", None)
        for root in self._batch_roots():
            if not self._matches_scope(root, user_id=user_id, tenant_id=tenant_id):
                continue
            state = self._read_batch_file(root)
            if not isinstance(state, dict):
                continue
            if all(str(state.get(key) or "") == str(value or "") for key, value in criteria.items()):
                return self._public(state)
        return None

    def _load_batch(self, batch_id: str, **scope) -> dict[str, Any]:
        root = self._batch_root(batch_id)
        self._assert_scope(root, **scope)
        state = self._read_batch_file(root)
        if not isinstance(state, dict):
            raise FundHoldingBatchNotFound(batch_id)
        return state

    @staticmethod
    def _has_manifest(state: dict[str, Any]) -> bool:
        return isinstance(state.get("_report_data_manifest"), dict) or bool(state.get("_report_data_manifest_ref"))

    def _read_batch_file(self, root: Path) -> dict[str, Any] | None:
        """Cache old inline files on read, but never migrate them just to display progress."""
        path = root / _BATCH_FILE
        if not path.is_file():
            return None
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            payload = self._batch_read_cache.get(key)
            if payload is None:
                payload = read_json(path)
                if not isinstance(payload, dict):
                    return None
                self._batch_read_cache[key] = payload
                while len(self._batch_read_cache) > 2:
                    self._batch_read_cache.popitem(last=False)
            self._batch_read_cache.move_to_end(key)
            # Mutable coordination state is caller-owned; the large frozen
            # input is shared read-only until an explicit consumer loads it.
            result = deepcopy({name: value for name, value in payload.items() if name != "_report_data_manifest"})
            if "_report_data_manifest" in payload:
                result["_report_data_manifest"] = payload["_report_data_manifest"]
            return result

    def _manifest_for_state(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Load exactly the frozen content, never replace it with newer evidence."""
        from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash

        inline = state.get("_report_data_manifest")
        relative = str(state.get("_report_data_manifest_ref") or "")
        if not relative:
            return inline if isinstance(inline, dict) else None
        digest = str(state.get("_report_data_manifest_content_hash") or "")
        root = self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root.resolve()
        path = (root / relative).resolve()
        if (not re.fullmatch(r"[0-9a-f]{64}", digest)
                or Path(relative).is_absolute()
                or relative != f"inputs/report-data-manifest-{digest}.json"
                or not path.is_relative_to(root)
                or not path.is_file()):
            raise ReportInputError("report_manifest_reference_invalid", "冻结 Manifest 引用无效或不在本批次目录中")
        if isinstance(inline, dict) and content_hash(inline) != digest:
            raise ReportInputError("report_manifest_content_mismatch", "冻结 Manifest 内容不一致，不能混入新证据")
        stat = path.stat()
        key = (str(path), digest, stat.st_mtime_ns, stat.st_size)
        with self._lock:
            manifest = self._manifest_cache.get(key)
            if manifest is None:
                manifest = read_json(path)
                if not isinstance(manifest, dict) or content_hash(manifest) != digest:
                    raise ReportInputError("report_manifest_content_mismatch", "冻结 Manifest 文件内容校验失败，请恢复原始输入")
                self._manifest_cache[key] = manifest
                while len(self._manifest_cache) > 2:
                    self._manifest_cache.popitem(last=False)
            self._manifest_cache.move_to_end(key)
            return manifest

    def _externalize_batch_manifest(self, state: dict[str, Any]) -> None:
        """Write one immutable input on creation/explicit update, not on reads."""
        inline = state.get("_report_data_manifest")
        if not isinstance(inline, dict):
            return
        from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash

        digest = content_hash(inline)
        if state.get("_report_data_manifest_ref"):
            self._manifest_for_state(state)  # Reject attempts to replace frozen evidence.
        else:
            root = self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root.resolve()
            relative = f"inputs/report-data-manifest-{digest}.json"
            path = (root / relative).resolve()
            if not path.is_relative_to(root):
                raise ReportInputError("report_manifest_reference_invalid", "冻结 Manifest 输入目录不在本批次内")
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
        if not (root / _BATCH_FILE).is_file():
            raise FundHoldingBatchNotFound(batch_id)
        return root

    def _batch_roots(self) -> list[Path]:
        root = self.settings.runs_root
        if not root.exists():
            return []
        return [path for path in sorted(root.iterdir(), reverse=True) if path.is_dir() and (path / _BATCH_FILE).is_file()]

    def _matches_scope(self, root: Path, *, user_id: str | None, tenant_id: str | None) -> bool:
        request = read_json(root / "request.json")
        if not isinstance(request, dict):
            return False
        if user_id is not None and request.get("user_id") != user_id:
            return False
        return not (tenant_id is not None and request.get("tenant_id") != tenant_id)

    def _assert_scope(self, root: Path, *, user_id: str | None = None, tenant_id: str | None = None) -> None:
        if not self._matches_scope(root, user_id=user_id, tenant_id=tenant_id):
            raise FundHoldingBatchNotFound(root.name)

    @staticmethod
    def _item(state: dict[str, Any], *, symbol: str, child_run_id: str) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in state.get("holdings") or []
                if str(item.get("symbol") or "") == symbol
                and str(item.get("child_run_id") or "") == child_run_id
            ),
            None,
        )

    @staticmethod
    def _detail_status(detail: dict[str, Any]) -> str:
        return str((detail.get("turn") or {}).get("status") or (detail.get("snapshot") or {}).get("status") or "")

    @staticmethod
    def _profile(value: str) -> str:
        profile = str(value or "").strip().lower()
        if profile not in {"lite", "medium", "deep"}:
            raise ValueError("research_profile 必须是 lite、medium 或 deep")
        return profile

    def _public_delivery_state(
        self,
        state: dict[str, Any],
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
        force_verify: bool = False,
    ) -> dict[str, Any]:
        """Expose no deliverable after its parent lineage stops validating."""

        should_verify = bool(
            self._has_fund_report_lineage()
            and self._has_manifest(state)
            and (
                force_verify or str(state.get("status") or "") != "running"
            )
        )
        if not should_verify:
            return self._public(state)
        parent_request = read_json(
            self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root
            / "request.json"
        ) or {}
        resolved_user = user_id if user_id is not None else parent_request.get("user_id")
        resolved_tenant = (
            tenant_id if tenant_id is not None else parent_request.get("tenant_id")
        )
        try:
            service = self.report_input_service
            validator = getattr(service, "validate_fund_report_manifest_reference", None)
            gateway_validator = getattr(getattr(service, "gateway", None), "validate_fund_report_manifest_reference", None)
            if callable(validator) and callable(gateway_validator):
                validator(
                    {"manifest_id": state.get("report_manifest_id"), "manifest_hash": state.get("report_manifest_hash")},
                    fund_code=str(state.get("fund_code") or ""),
                    expected_symbols=self._supported_symbols(state),
                    user_id=resolved_user, tenant_id=resolved_tenant,
                )
            else:
                self._trusted_fund_manifest(
                    self._manifest_for_state(state) or {},
                    fund_code=str(state.get("fund_code") or ""),
                    symbols=self._supported_symbols(state),
                    user_id=resolved_user,
                    tenant_id=resolved_tenant,
                )
        except ReportInputError as exc:
            invalidated = dict(state)
            invalidated["status"] = "failed"
            invalidated["report_manifest_status"] = "invalidated"
            invalidated["report_manifest_error_code"] = exc.code
            invalidated["data_gap"] = list(
                dict.fromkeys(
                    [
                        *list(state.get("data_gap") or []),
                        "fund_report_parent_dependency_invalidated",
                    ]
                )
            )
            invalidated_holdings: list[dict[str, Any]] = []
            for source in state.get("holdings") or []:
                item = dict(source)
                if item.get("supported"):
                    item["status"] = "failed"
                    item["failure_reason_code"] = exc.code
                    item["report_available"] = False
                    item["error"] = "父基金 PIT Bundle 或冻结报告 manifest 已失效"
                    item["data_gap"] = list(
                        dict.fromkeys(
                            [
                                *list(item.get("data_gap") or []),
                                "fund_report_parent_dependency_invalidated",
                            ]
                        )
                    )
                invalidated_holdings.append(item)
            invalidated["holdings"] = invalidated_holdings
            counts = dict(state.get("counts") or {})
            supported = sum(1 for item in invalidated_holdings if item.get("supported"))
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
            return self._public(invalidated)
        return self._public(state)

    def _public(self, state: dict[str, Any]) -> dict[str, Any]:
        payload = {
            key: value
            for key, value in state.items()
            if key not in {"request_id", "source_data_gap"} and not key.startswith("_report_data_manifest")
        }
        # Batches written by older coordinators only persisted the word
        # ``gated``.  Enrich those immutable historical rows on read from the
        # child ArtifactBoard so users immediately see every critical and fix
        # without regenerating the whole batch.
        payload["holdings"] = [dict(item) for item in list(payload.get("holdings") or [])]
        for item in payload["holdings"]:
            error = str(item.get("error") or "")
            child_run_id = str(item.get("child_run_id") or "")
            if item.get("canonical_reused"):
                item["cache_reason"] = (
                    "fixed_manifest_and_pins_match" if self._has_manifest(state)
                    else "legacy_canonical_key_match"
                )
            if child_run_id:
                try:
                    root = self.agent_os.run_store.load_run_paths(child_run_id).root
                except FileNotFoundError:
                    root = None
                if root is not None and item.get("status") == "running":
                    progress = read_json(root / "execution_progress.json")
                    if isinstance(progress, dict):
                        item["progress"] = progress
                metrics = read_json(root / "execution_metrics.json") if root is not None else None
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
        return localize_public_error_fields(payload)

    @staticmethod
    def _future_key(batch_id: str, symbol: object, child_run_id: object) -> str:
        return f"{batch_id}:{symbol}:{child_run_id}"

    def _forget_future(self, key: str) -> None:
        with self._lock:
            self._futures.pop(key, None)

    @staticmethod
    def _report_filename(item: dict[str, Any]) -> str:
        safe_name = "".join(char for char in str(item.get("name") or "") if char not in '\\/:*?"<>|').strip()
        return f"{int(item.get('rank') or 0):02d}_{item['symbol']}_{safe_name or item['symbol']}.pdf"

    @staticmethod
    def _zip_readme(state: dict[str, Any], *, included: int, zip_errors: list[str]) -> str:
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
                + (f"；缺口：{', '.join(item.get('data_gap') or [])}" if item.get("data_gap") else "")
            )
            for item in state["holdings"]
        )
        if zip_errors:
            lines.extend(["", "ZIP生成异常：", *[f"- {error}" for error in zip_errors]])
        return "\n".join(lines) + "\n"


__all__ = [
    "FundHoldingBatchConflict",
    "FundHoldingBatchNotFound",
    "FundHoldingReportService",
    "FundHoldingReportsUnavailable",
    "StaleHoldingsConfirmationRequired",
]
