from __future__ import annotations

import zipfile
from collections.abc import Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast
from zoneinfo import ZoneInfo

from research_system.api.agent_os_run_service import (
    AgentOSRunService,
    HoldingBatchRecovery,
)
from research_system.api.holding_batch_store import (
    FundHoldingBatchNotFound,
    parse_batch_owner,
)
from research_system.api.holding_report_delivery import (
    invalidate_delivery,
)
from research_system.api.holding_report_execution import HoldingReportExecution
from research_system.common import isolate_optional_operation, utc_now_iso
from research_system.market_data import (
    DatabaseReportInputGateway,
    ReportInputError,
    ReportInputService,
    bundle_hashes_for_symbols,
    normalize_manifest,
    slots_for_manifest,
)
from research_system.runtime import (
    AgentOS,
    Settings,
    finance,
    generate_ulid,
    localize_public_error_fields,
    read_json,
    record_runtime_failure,
)
from research_system.schemas import RequestEnvelope

_holdings = finance.holdings
StaleHoldingsConfirmationRequired = _holdings.StaleHoldingsConfirmationRequired
freeze_fund_holdings = _holdings.freeze_fund_holdings
require_stale_confirmation = _holdings.require_stale_confirmation
_renderer = finance.renderer
render_uzi_native_html = _renderer.render_uzi_native_html
render_uzi_native_pdf = _renderer.render_uzi_native_pdf

_TERMINAL_ITEM_STATUSES = {
    "completed", "completed_partial", "failed", "cancelled", "unsupported"
}
_RECOVERABLE_BATCH_STATUSES = {"running"}


class FundHoldingBatchConflict(ValueError):
    pass


class FundHoldingReportsUnavailable(ValueError):
    pass


class _ReferenceValidator(Protocol):
    def __call__(
        self, manifest: dict[str, object], *, fund_code: str, expected_symbols: list[str],
        user_id: str | None, tenant_id: str | None,
    ) -> object: ...


def _validates_fund_references(gateway: object) -> bool:
    # Embedded gateways may only load full manifests.
    return type(gateway) is DatabaseReportInputGateway or callable(
        getattr(gateway, "validate_fund_report_manifest_reference", None)
    )


def _reference_validator(service: object) -> _ReferenceValidator | None:
    if type(service) is ReportInputService:
        return service.validate_fund_report_manifest_reference if _validates_fund_references(service.gateway) else None
    # Both the injected service and its gateway must support reference validation.
    validator = getattr(service, "validate_fund_report_manifest_reference", None)
    supports_references = _validates_fund_references(getattr(service, "gateway", None))
    return cast(_ReferenceValidator, validator) if callable(validator) and supports_references else None


class _EquityReferenceValidator(Protocol):
    def __call__(
        self, *, manifest_id: str, manifest_hash: str, user_id: str | None, tenant_id: str | None,
    ) -> Mapping[str, object]: ...


def _equity_reference_validator(service: object) -> _EquityReferenceValidator | None:
    if type(service) is ReportInputService and type(service.gateway) is DatabaseReportInputGateway:
        return service.gateway.validate_frozen_report_manifest_reference
    # Injected gateways can support full manifests only.
    gateway = getattr(service, "gateway", None)
    validate = getattr(gateway, "validate_frozen_report_manifest_reference", None)
    return cast(_EquityReferenceValidator, validate) if callable(validate) else None


class _BatchSource(NamedTuple):
    frozen: dict[str, Any]
    source_run_id: str | None
    fund_bundle_id: str | None
    as_of_date: str
    profile: str
    pin_set_hash: str
    user_id: str | None
    tenant_id: str | None
    single_stock: bool


class _BatchManifest(NamedTuple):
    document: dict[str, object] | None
    manifest_id: object
    manifest_hash: str
    bundle_hashes: dict[str, str]


def _parse_parent_bundle(
    manifest: Mapping[str, Any] | None, bundle_id: str | None,
) -> str | None:
    if manifest is None:
        return bundle_id
    for dependency in list(manifest.get("dependencies") or []):
        if dependency.get("dependency_kind") == "fund_top_holdings":
            pinned_parent = str(dependency.get("bundle_id") or "")
            if bundle_id and pinned_parent != bundle_id:
                raise ReportInputError("fund_bundle_manifest_mismatch", "基金 Bundle 与冻结 Manifest 不一致")
            bundle_id = pinned_parent or bundle_id
    return bundle_id


class FundHoldingReportService(HoldingReportExecution, HoldingBatchRecovery):
    """Persist and supervise one fund-to-stock-report fan-out outside Pack logic."""

    def __init__(
        self, *, settings: Settings, agent_os: AgentOS, run_service: AgentOSRunService,
    ) -> None:
        # Resolve the configured reader at use time, including for existing batches.
        def read_document(path: Path) -> object:
            return read_json(path)

        super().__init__(settings, agent_os, read_document)
        self.run_service = run_service
        # Embedded settings may omit limits; keep the same conversion order.
        local = type(settings) is Settings
        workers = settings.fund_holding_report_concurrency if local else getattr(
            settings, "fund_holding_report_concurrency", 2,
        )
        self.max_concurrency = max(1, min(int(workers), 5))
        llm_workers = settings.uzi_llm_max_concurrency if local else getattr(settings, "uzi_llm_max_concurrency", 2)
        self.llm_max_concurrency = max(1, int(llm_workers))
        retries = settings.fund_holding_report_max_auto_retries if local else getattr(
            settings, "fund_holding_report_max_auto_retries", 3,
        )
        self.max_auto_retries = max(0, int(retries))
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrency,
            thread_name_prefix="cognitrade-fund-holding",
        )
        self._futures: dict[str, Future[None]] = {}
        self._closed = False
        # A run-only plugin can omit the batch binding.
        if type(run_service) is AgentOSRunService:
            run_service.bind_fund_holding_reports(self)
        elif callable(binder := getattr(run_service, "bind_fund_holding_reports", None)):
            binder(self)
        self._recover_batches()

    def close(self) -> None:
        self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)

    def recover_pending_batches(self) -> None:
        """Resume persisted batches after the DB report boundary is bound."""

        self._recover_batches()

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
        single_stock: bool = False,
        stock_name: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_profile = self._profile(profile)
        if not single_stock and self._has_fund_report_lineage() and int(top_n) != 10:
            raise ReportInputError(
                "fund_top_ten_required",
                "数据库基金报告路径必须且只能分析前十大持仓",
            )
        source = self._parse_batch_source(
            source_run_id=source_run_id, fund_code=fund_code, source_artifact_id=source_artifact_id,
            top_n=top_n, profile=normalized_profile,
            as_of_date=str(as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat())[:10],
            fund_bundle_id=None if single_stock else _parse_parent_bundle(report_manifest, fund_bundle_id),
            single_stock=single_stock, stock_name=stock_name,
            confirm_stale=confirm_stale, pin_set_hash=pin_set_hash, user_id=user_id, tenant_id=tenant_id,
        )
        manifest = self._resolve_batch_manifest(source, report_manifest)
        reusable = {
            str(symbol): dict(payload)
            for symbol, payload in canonical_reuse.items()
        } if canonical_reuse else {}
        selected = (
            {str(symbol).strip() for symbol in selected_symbols if str(symbol).strip()}
            if selected_symbols is not None
            else None
        )
        with self._lock:
            frozen = source.frozen
            existing = self._find_existing(
                source_run_id=source.source_run_id,
                source_artifact_id=str(frozen["source_artifact_id"]),
                single_stock=single_stock,
                fund_code=str(frozen["fund_code"]),
                profile=source.profile,
                top_n=int(frozen["top_n"]),
                as_of_date=source.as_of_date,
                pin_set_hash=source.pin_set_hash,
                report_manifest_hash=manifest.manifest_hash,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            # Regeneration may create history only after the matching batch is terminal.
            if existing is not None and (existing.get("status") == "running" or not force):
                return existing
            batch_id = generate_ulid()
            request = self._create_parent_run(batch_id, source, manifest)
            now = utc_now_iso()
            holdings: list[dict[str, object]] = []
            state = self._initial_batch(batch_id, request.request_id, source, manifest, now, holdings)
            if source.single_stock:
                items = cast(list[dict[str, object]], cast(dict[str, object], manifest.document)["items"])
                state["equity_bundle_id"] = items[0]["bundle_id"]
            self._externalize_batch_manifest(state)
            for holding in list(frozen["holdings"]):
                holdings.append(self._initial_item(state, holding, reusable, selected, now))
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_batch_created")
            for item in holdings:
                if item["status"] == "queued":
                    self._submit_item(batch_id, str(item["symbol"]), str(item["child_run_id"]))
            return self._public(state)

    def _parse_batch_source(
        self, *, source_run_id: str | None, fund_code: str, source_artifact_id: str | None,
        top_n: int, profile: str, as_of_date: str, fund_bundle_id: str | None,
        confirm_stale: bool, pin_set_hash: str | None, user_id: str | None, tenant_id: str | None,
        single_stock: bool, stock_name: str | None,
    ) -> _BatchSource:
        if single_stock:
            source_run_id = None
            bundle_input = self.resolve_single_stock_input(
                symbol=fund_code, as_of_date=as_of_date, stock_name=stock_name,
                user_id=user_id, tenant_id=tenant_id,
            )
        else:
            bundle_input = self.resolve_fund_input(
                fund_code=fund_code,
                as_of_date=as_of_date,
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
                now=date.fromisoformat(as_of_date),
            )
        require_stale_confirmation(frozen, confirmed=confirm_stale)
        return _BatchSource(
            frozen, source_run_id, fund_bundle_id, as_of_date, profile,
            str(pin_set_hash or "legacy-unpinned"), user_id, tenant_id, single_stock,
        )

    def _resolve_batch_manifest(
        self, source: _BatchSource, report_manifest: dict[str, object] | None,
    ) -> _BatchManifest:
        frozen = source.frozen
        supported_symbols = self._supported_symbols(frozen)
        if report_manifest is None and self.report_input_service is not None:
            source_context = {"market": "CN_EQUITY"} if source.single_stock else {
                "source_run_id": source.source_run_id,
                "source_fund_artifact_id": frozen["source_artifact_id"],
                "fund_code": frozen["fund_code"],
                "fund_bundle_id": source.fund_bundle_id,
            }
            report_manifest = self.freeze_report_inputs(
                [frozen["fund_code"]] if source.single_stock else supported_symbols,
                as_of_date=source.as_of_date,
                profile=source.profile,
                pin_set_hash=source.pin_set_hash,
                user_id=source.user_id,
                tenant_id=source.tenant_id,
                context={**source_context, "holdings": frozen["holdings"]},
            )
        if source.single_stock and report_manifest is None:
            raise ReportInputError("report_manifest_missing", "单股报告需要已冻结的股票 Bundle")
        if report_manifest is not None:
            report_manifest = self._trusted_fund_manifest(
                report_manifest,
                fund_code=str(frozen["fund_code"]),
                symbols=supported_symbols,
                single_stock=source.single_stock,
                user_id=source.user_id,
                tenant_id=source.tenant_id,
            )
            if not source.single_stock and self._has_fund_report_lineage():
                self._assert_source_matches_fund_manifest(frozen, report_manifest)
        manifest_hash = report_manifest.get("manifest_hash") if report_manifest else None
        return _BatchManifest(
            report_manifest, report_manifest.get("manifest_id") if report_manifest else None,
            str(manifest_hash or "legacy-unverified"),
            bundle_hashes_for_symbols(report_manifest, supported_symbols),
        )

    def _create_parent_run(
        self, batch_id: str, source: _BatchSource, manifest: _BatchManifest,
    ) -> RequestEnvelope:
        frozen = source.frozen
        request = RequestEnvelope(
            intent="fund_holding_research",
            user_query=(
                f"为股票 {frozen['fund_code']} 生成 {source.profile} 档股票报告"
                if source.single_stock else
                f"为基金 {frozen['fund_name']}（{frozen['fund_code']}）的最新披露前 {frozen['top_n']} 大持仓"
                f"生成 {source.profile} 档股票报告"
            ),
            user_id=source.user_id,
            tenant_id=source.tenant_id,
            idempotency_key=f"fund-holding-batch:{batch_id}",
            slots={
                "source_fund_run_id": source.source_run_id,
                "source_fund_artifact_id": frozen["source_artifact_id"],
                "fund_code": frozen["fund_code"],
                "research_profile": source.profile,
                "top_n": int(frozen["top_n"]),
                "as_of_date": source.as_of_date,
                "pin_set_hash": source.pin_set_hash,
                "report_manifest_id": manifest.manifest_id,
                "report_manifest_hash": manifest.manifest_hash,
            },
            constraints={"managed_fund_holding_batch": True},
        )
        self.agent_os.run_store.create_run(
            request,
            "fund_holding_research",
            run_id=batch_id,
        )
        return request

    def _initial_batch(
        self, batch_id: str, request_id: str, source: _BatchSource,
        manifest: _BatchManifest, now: str, holdings: list[dict[str, object]],
    ) -> dict[str, object]:
        frozen = source.frozen
        return {
            "batch_id": batch_id,
            "request_id": request_id,
            "source_run_id": source.source_run_id,
            "source_artifact_id": frozen["source_artifact_id"],
            "single_stock": source.single_stock,
            "fund_bundle_id": source.fund_bundle_id,
            "fund_bundle_manifest_hash": frozen.get("fund_bundle_manifest_hash"),
            "fund_code": frozen["fund_code"],
            "fund_name": frozen["fund_name"],
            "fund_type": frozen.get("fund_type"),
            "profile": source.profile,
            "top_n": int(frozen["top_n"]),
            "as_of_date": source.as_of_date,
            "pin_set_hash": source.pin_set_hash,
            "report_manifest_id": manifest.manifest_id,
            "report_manifest_hash": manifest.manifest_hash,
            "bundle_manifest_hashes": manifest.bundle_hashes,
            "_report_data_manifest": manifest.document,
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
            "source_data_gap": list(frozen["data_gap"]),
            "data_gap": list(frozen["data_gap"]),
            "holdings": holdings,
            "counts": {},
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
        }

    def _initial_item(
        self, state: dict[str, object], holding: Mapping[str, object],
        reusable: Mapping[str, Mapping[str, object]], selected: set[str] | None, now: str,
    ) -> dict[str, object]:
        item: dict[str, object] = {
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
        return item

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
            with isolate_optional_operation("holdings.cancel_child"):
                self.run_service.cancel(
                    child_run_id,
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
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
            if frozen_manifest is not None:
                self._trusted_fund_manifest(
                    frozen_manifest,
                    fund_code=str(state.get("fund_code") or ""),
                    symbols=self._supported_symbols(state),
                    single_stock=bool(state.get("single_stock")),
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
        parent_request = parse_batch_owner(read_json(
            self.agent_os.run_store.load_run_paths(state["batch_id"]).root / "request.json"
        ))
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
        if frozen_manifest is not None:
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

    def _submit_item(self, batch_id: str, symbol: str, child_run_id: str) -> None:
        if self._closed:
            return
        key = self._future_key(batch_id, symbol, child_run_id)
        if key in self._futures and not self._futures[key].done():
            return
        future = self._executor.submit(self._execute_item, batch_id, symbol, child_run_id)
        self._futures[key] = future
        future.add_done_callback(lambda _future: self._forget_future(key))

    def _recover_batches(self) -> None:
        for root in self._batch_roots():
            state = self._read_batch_file(root)
            if state is None or state.get("status") not in _RECOVERABLE_BATCH_STATUSES:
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

    def _find_existing(self, *, user_id: str | None, tenant_id: str | None, **criteria: object) -> dict[str, Any] | None:
        for root in self._batch_roots():
            if not self._matches_scope(root, user_id=user_id, tenant_id=tenant_id):
                continue
            state = self._read_batch_file(root)
            if state is None:
                continue
            if all(str(state.get(key) or "") == str(value or "") for key, value in criteria.items()):
                return self._public(state)
        return None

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
            (state.get("single_stock") or self._has_fund_report_lineage())
            and self._has_manifest(state)
            and (
                force_verify or str(state.get("status") or "") != "running"
            )
        )
        if not should_verify:
            return self._public(state)
        parent_request = parse_batch_owner(read_json(
            self.agent_os.run_store.load_run_paths(str(state["batch_id"])).root
            / "request.json"
        ))
        resolved_user = user_id if user_id is not None else parent_request.get("user_id")
        resolved_tenant = (
            tenant_id if tenant_id is not None else parent_request.get("tenant_id")
        )
        try:
            service = self.report_input_service
            single_stock = bool(state.get("single_stock"))
            if single_stock and (validate := _equity_reference_validator(service)) is not None:
                reference = validate(
                    manifest_id=state["report_manifest_id"], manifest_hash=state["report_manifest_hash"],
                    user_id=resolved_user, tenant_id=resolved_tenant,
                )
                normalize_manifest(reference, expected_symbols=[state["fund_code"]])
            elif not single_stock and (validator := _reference_validator(service)) is not None:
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
                    single_stock=single_stock,
                    user_id=resolved_user,
                    tenant_id=resolved_tenant,
                )
        except ReportInputError as exc:
            return self._public(invalidate_delivery(state, exc.code))
        return self._public(state)

    @staticmethod
    def _future_key(batch_id: str, symbol: object, child_run_id: object) -> str:
        return f"{batch_id}:{symbol}:{child_run_id}"

    def _forget_future(self, key: str) -> None:
        with self._lock:
            self._futures.pop(key, None)

__all__ = [
    "FundHoldingBatchConflict",
    "FundHoldingBatchNotFound",
    "FundHoldingReportService",
    "FundHoldingReportsUnavailable",
    "StaleHoldingsConfirmationRequired",
]
