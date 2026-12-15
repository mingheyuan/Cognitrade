"""Read-only repair instructions at the report → data-center boundary.

This module creates no jobs. A consumer must explicitly submit collection,
confirm publication, then request an input revision before report execution.
"""
from collections.abc import Mapping
from datetime import date
from typing import Any

from pydantic import ValidationError

from research_system.contracts.report_sources import HoldingReportSource
from research_system.market_data.historical import capability_for_dimension
from research_system.market_data.instruments import SecurityIdentityResolver
from research_system.market_data.research_requests import ResearchDocumentRequest
from research_system.runtime.domain_packs.finance import finance
from research_system.runtime.event_store import record_runtime_failure

native_recovery = finance.report_recovery.native_recovery


def report_repair_plan(content: Mapping[str, object], *, symbol: str, as_of: date,
                       today: date) -> dict[str, Any]:
    source = HoldingReportSource.from_db(content)
    recovery = native_recovery(source)
    evidence = source.qualitative_stages
    pending = {}
    for stage in evidence:
        for row in stage.pending_evidence:
            try:
                lead = ResearchDocumentRequest.model_validate({
                    "dimension": row.get("dimension"), "url": row.get("url"),
                })
            except ValidationError as exc:
                # A rejected URL cannot authorize collection. Other leads remain independent.
                record_runtime_failure("reports.invalid_evidence_lead", exc)
            else:
                pending[(lead.dimension, lead.url)] = lead.model_dump()
    document_requests = list(pending.values())[:12]
    pending_dimensions = {row["dimension"] for row in document_requests}
    dimensions = sorted(set(recovery["dimensions"]) | pending_dimensions)
    research_gaps = {
        gap.split(":", 1)[0] for stage in evidence for gap in stage.input_gaps
        if gap.endswith(":frozen_citations_unavailable")
    }
    rows, collectable = [], []
    for dimension in dimensions:
        capability = capability_for_dimension(dimension)
        can_collect = as_of == today or capability.can_reconstruct or dimension in pending_dimensions
        missing_original = any(result.parse_missing_original(dimension) for result in source.results)
        rows.append({
            "dimension": dimension,
            "action": "collect_data" if can_collect else "historical_archive_required",
            "retryable": can_collect,
            "historical_strategy": capability.strategy,
            "reason": "new_source_requires_verification" if dimension in pending_dimensions else
                      "native_empty_input_not_retained" if missing_original else
                      "frozen_citations_unavailable" if dimension in research_gaps else "native_data_gap",
            "limitation": None if can_collect else "现有接口没有此维度的历史恢复能力；需要当时的可信归档，不能用当前数据填入历史日期，也不能保证原生自审允许降级交付。",
        })
        if can_collect:
            collectable.append(dimension)
    request = None
    if collectable:
        request = {
            "symbols": [SecurityIdentityResolver().resolve_stock(symbol).symbol], "asset_family": "equity",
            "start_date": as_of.isoformat(), "end_date": as_of.isoformat(),
            "dimensions": collectable, "mode": "missing_or_stale" if document_requests else "force_all",
            "max_concurrency": 5, "publish_when_complete": False,
            "include_research_archive": bool(set(collectable) & research_gaps or document_requests),
        }
        if document_requests:
            request["research_document_requests"] = document_requests
    return {
        "symbol": symbol, "as_of_date": as_of.isoformat(), "recovery": recovery,
        "dimensions": rows, "collection_request": request,
        "pending_evidence": document_requests,
        "collection_requires_confirmation": True,
        "report_retry": {"symbols": [symbol], "refresh_inputs": bool(collectable), "confirmed": False},
        "fund_holdings_recollection": False,
        "notes": ["研究允许补充资料；旧输入版本不可变，不代表研究范围不可扩展。",
                  "新 URL 只是待核实线索，不保证原文可用或历史可见，不能直接当报告证据。",
                  "采集结束后先确认新 Bundle，再显式修订报告输入；本接口不启动任何采集或模型调用。",
                  "可重试仅表示有数据源路径，不保证返回非空或通过原生自审。"],
    }
