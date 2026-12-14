from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from research_system.api.dependencies import (
    ApiPrincipal,
    get_report_orchestration,
    get_settings,
    get_signal_engine,
    require_principal,
    require_role,
)
from research_system.api.errors import ApiError
from research_system.api.route_support import call_strategy_service as _call
from research_system.runtime.platform.settings import Settings
from research_system.strategies.contracts import FORMAL_FACTOR_CATALOG
from research_system.strategies.factors import summarize_uzi_factor_collection

router = APIRouter(prefix="/finance", tags=["strategy reports and signals"])


class ReportJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignment_id: str = Field(min_length=1, max_length=64)
    strategy_version_id: str | None = Field(default=None, min_length=1, max_length=64)
    as_of_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    source_run_id: str | None = Field(default=None, max_length=64)
    fund_bundle_id: str | None = Field(default=None, min_length=1, max_length=64)
    effective_date_policy: Literal["live_cutoff", "backfill_next_trading_day"] = "live_cutoff"

    @model_validator(mode="after")
    def valid_dates(self) -> "ReportJobRequest":
        if self.as_of_date is not None and (self.start_date is not None or self.end_date is not None):
            raise ValueError("as_of_date 不能与日期区间同时提供")
        if self.as_of_date is None and (self.start_date is None or self.end_date is None):
            raise ValueError("请提供 as_of_date，或同时提供 start_date/end_date")
        if self.fund_bundle_id and self.start_date != self.end_date:
            raise ValueError("指定 fund_bundle_id 仅支持单日任务")
        return self

    def date_range(self) -> tuple[date, date]:
        if self.as_of_date is not None:
            return self.as_of_date, self.as_of_date
        assert self.start_date is not None and self.end_date is not None
        return self.start_date, self.end_date


class RetryReportJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[str] = Field(default_factory=list, max_length=20)
    full_rerun: bool = False
    confirmed: bool = False
    refresh_inputs: bool = False


class SignalPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignment_id: str = Field(min_length=1, max_length=64)
    report_set_id: str = Field(min_length=1, max_length=64)
    draft_strategy_id: str | None = Field(default=None, max_length=64)


class GenerateSignalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignment_id: str = Field(min_length=1, max_length=64)
    report_set_id: str = Field(min_length=1, max_length=64)


class SchedulerTickRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    now: datetime | None = None


@router.post("/report-backfills/estimate")
async def estimate_report_backfill(
    payload: ReportJobRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    start_date, end_date = payload.date_range()
    return await _call(
        service.estimate,
        principal,
        assignment_id=payload.assignment_id,
        strategy_version_id=payload.strategy_version_id,
        start_date=start_date,
        end_date=end_date,
        source_run_id=payload.source_run_id,
        fund_bundle_id=payload.fund_bundle_id,
    )


@router.post("/scheduler/tick")
async def run_scheduler_tick(
    payload: SchedulerTickRequest,
    _principal: ApiPrincipal = Depends(require_role("admin")),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    job_ids = await run_in_threadpool(service.run_due_schedules, now=payload.now)
    return {"job_ids": job_ids, "count": len(job_ids)}


@router.post("/report-jobs", status_code=status.HTTP_202_ACCEPTED)
async def create_report_job(
    payload: ReportJobRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    start_date, end_date = payload.date_range()
    return await _call(
        service.create_job,
        principal,
        assignment_id=payload.assignment_id,
        strategy_version_id=payload.strategy_version_id,
        start_date=start_date,
        end_date=end_date,
        source_run_id=payload.source_run_id,
        fund_bundle_id=payload.fund_bundle_id,
        effective_date_policy=payload.effective_date_policy,
        manual=True,
    )


@router.post("/report-backfills", status_code=status.HTTP_202_ACCEPTED)
async def create_report_backfill(
    payload: ReportJobRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await create_report_job(payload, principal, service)


@router.get("/report-jobs")
async def list_report_jobs(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.list_jobs, principal, limit=limit)


@router.get("/report-jobs/{job_id}")
async def get_report_job(
    job_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.get_job, principal, job_id)


@router.post("/report-jobs/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry_report_job(
    job_id: str,
    payload: RetryReportJobRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(
        service.retry,
        principal,
        job_id,
        symbols=payload.symbols,
        full_rerun=payload.full_rerun,
        confirmed=payload.confirmed,
        refresh_inputs=payload.refresh_inputs,
    )


@router.get("/report-jobs/{job_id}/repair-plan")
async def get_report_repair_plan(
    job_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.repair_plan, principal, job_id)


@router.post("/report-jobs/{job_id}/pause")
async def pause_report_job(
    job_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.pause, principal, job_id)


@router.post("/report-jobs/{job_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume_report_job(
    job_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.resume, principal, job_id)


@router.get("/daily-report-sets")
async def list_daily_report_sets(
    fund_code: str | None = None,
    as_of_date: date | None = None,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(
        service.list_report_sets,
        principal,
        fund_code=fund_code,
        as_of_date=as_of_date,
    )


@router.get("/daily-report-sets/{report_set_id}")
async def get_daily_report_set(
    report_set_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_report_orchestration),
) -> dict[str, Any]:
    return await _call(service.get_report_set, principal, report_set_id)


@router.post("/signal-previews")
async def preview_signal(
    payload: SignalPreviewRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_signal_engine),
) -> dict[str, Any]:
    return await _call(
        service.preview,
        principal,
        assignment_id=payload.assignment_id,
        report_set_id=payload.report_set_id,
        draft_strategy_id=payload.draft_strategy_id,
    )


@router.post("/trade-signals/recompute")
async def recompute_trade_signals(
    payload: GenerateSignalRequest,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_signal_engine),
) -> dict[str, Any]:
    return await _call(
        service.recompute,
        principal,
        assignment_id=payload.assignment_id,
        report_set_id=payload.report_set_id,
    )


@router.get("/trade-signals")
async def list_trade_signals(
    assignment_id: str | None = None,
    subject_code: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_signal_engine),
) -> dict[str, Any]:
    return await _call(
        service.list_signals,
        principal,
        assignment_id=assignment_id,
        subject_code=subject_code,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/trade-signals/{signal_id}")
async def get_trade_signal(
    signal_id: str,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_signal_engine),
) -> dict[str, Any]:
    return await _call(service.get_signal, principal, signal_id)


@router.get("/factors/catalog")
async def get_factor_catalog() -> dict[str, Any]:
    groups_map: dict[str, str] = {}
    for item in FORMAL_FACTOR_CATALOG:
        groups_map.setdefault(item["group"], item["group_label"])
    return {
        "total_count": len(FORMAL_FACTOR_CATALOG),
        "groups": [{"id": gid, "label": glabel} for gid, glabel in groups_map.items()],
        "factors": list(FORMAL_FACTOR_CATALOG),
    }


@router.get("/factors/uzi")
async def get_uzi_factors(
    run_id: str | None = None,
    report_set_id: str | None = None,
    symbol: str | None = None,
    principal: ApiPrincipal = Depends(require_principal),
    service=Depends(get_signal_engine),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if report_set_id:
        data = await _call(
            service.extract_uzi_factors_from_report_set,
            principal,
            report_set_id,
            symbol=symbol,
        )
        return {
            **data,
            "available_runs": await run_in_threadpool(_list_uzi_runs, settings.runs_root),
            "catalog": [item for item in FORMAL_FACTOR_CATALOG if item["group"].startswith("uzi_")],
        }
    return await run_in_threadpool(
        _extract_uzi_factors_from_runs,
        settings.runs_root,
        run_id=run_id,
        symbol=symbol,
    )


def _read_run_uzi_artifacts(artifact_board_path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    native_content: dict[str, Any] | None = None
    weights_by_symbol: dict[str, tuple[str | None, float | None]] = {}
    if not artifact_board_path.is_file():
        return None, weights_by_symbol
    try:
        with artifact_board_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                atype = item.get("artifact_type")
                if atype == "uzi_native_analysis" and isinstance(item.get("content"), dict):
                    native_content = item["content"]
                elif atype == "research_report" and isinstance(item.get("content"), dict):
                    holdings = item["content"].get("portfolio_holdings") or []
                    for h in holdings:
                        if not isinstance(h, dict):
                            continue
                        sym = str(h.get("ticker") or h.get("symbol") or "").strip().upper()
                        if sym:
                            w = h.get("weight")
                            try:
                                w_num = float(w) if w is not None else None
                            except (TypeError, ValueError):
                                w_num = None
                            weights_by_symbol[sym] = (h.get("name"), w_num)
    except OSError:
        return None, weights_by_symbol
    return native_content, weights_by_symbol


def _has_uzi_analysis(path: Path) -> bool:
    needle = b'"uzi_native_analysis"'
    overlap = b""
    with path.open("rb") as board:
        while chunk := board.read(64 * 1024):
            window = overlap + chunk
            if needle in window:
                return True
            overlap = window[-(len(needle) - 1):]
    return False


def _list_uzi_runs(runs_root: Path, *, limit: int = 12) -> list[dict[str, Any]]:
    root = Path(runs_root)
    if not root.is_dir():
        return []
    dirs_with_mtime: list[tuple[float, Path]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        ab_path = entry / "artifact_board.jsonl"
        try:
            if ab_path.is_file():
                dirs_with_mtime.append((ab_path.stat().st_mtime, entry))
        except OSError:
            continue
    dirs_with_mtime.sort(key=lambda pair: pair[0], reverse=True)
    runs: list[dict[str, Any]] = []
    for mtime, entry in dirs_with_mtime:
        try:
            if not _has_uzi_analysis(entry / "artifact_board.jsonl"):
                continue
            runs.append(
                {
                    "run_id": entry.name,
                    "updated_at": datetime.fromtimestamp(mtime).isoformat(),
                }
            )
            if len(runs) >= limit:
                break
        except OSError:
            continue
    return runs


def _extract_uzi_factors_from_runs(
    runs_root: Path,
    *,
    run_id: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    available_runs = _list_uzi_runs(runs_root)
    chosen_run_id = str(run_id or "").strip() or (available_runs[0]["run_id"] if available_runs else "")
    catalog = [item for item in FORMAL_FACTOR_CATALOG if item["group"].startswith("uzi_")]
    if not chosen_run_id:
        return {
            "source": {"kind": "workspace_run", "run_id": None},
            "available_runs": available_runs,
            "catalog": catalog,
            "portfolio_factors": {},
            "stocks": [],
        }

    run_dir = (Path(runs_root) / Path(chosen_run_id).name).resolve()
    native_content, weights_by_symbol = _read_run_uzi_artifacts(run_dir / "artifact_board.jsonl")
    if native_content is None:
        if run_id:
            raise ApiError(
                status_code=404,
                code="uzi_analysis_not_found",
                message=f"未在运行 {chosen_run_id} 中找到 UZI 原生分析产物",
            )
        return {
            "source": {"kind": "workspace_run", "run_id": None},
            "available_runs": available_runs,
            "catalog": catalog,
            "portfolio_factors": {},
            "stocks": [],
        }

    results = list(native_content.get("results") or [])
    hc = native_content.get("holding_context") or {}
    if isinstance(hc, dict):
        for sym_k, ctx_v in hc.items():
            if isinstance(ctx_v, dict):
                su = str(sym_k).strip().upper()
                if su not in weights_by_symbol:
                    try:
                        w = float(ctx_v["weight"]) if ctx_v.get("weight") is not None else None
                    except (TypeError, ValueError):
                        w = None
                    weights_by_symbol[su] = (ctx_v.get("name"), w)

    enriched: list[dict[str, Any]] = []
    target = str(symbol or "").strip().upper()
    for r in results:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        if target and sym not in {target, target.split(".")[0]} and not sym.startswith(f"{target.split('.')[0]}."):
            continue
        ctx_name, ctx_weight = weights_by_symbol.get(sym, (None, None))
        enriched.append(
            {
                **r,
                "name": ctx_name or (r.get("synthesis") or {}).get("name") or sym,
                "weight": ctx_weight,
            }
        )
    summary = summarize_uzi_factor_collection(enriched)
    return {
        "source": {
            "kind": "workspace_run",
            "run_id": chosen_run_id,
            "profile": native_content.get("profile"),
            "methodology_version": native_content.get("methodology_version"),
        },
        "available_runs": available_runs,
        "catalog": catalog,
        "portfolio_factors": summary["portfolio_factors"],
        "stocks": summary["stocks"],
    }

__all__ = ["router"]
