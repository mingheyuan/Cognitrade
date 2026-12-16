from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass, field
from threading import Event, Lock
from types import ModuleType
from typing import (
    Any,
    cast,
)

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_mapping,
    parse_records,
    parse_section,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_panel import (
    initialize_native_imports,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import ProgressCallback
from domain_packs.finance_ashare.subagents.uzi_analysis_results import (
    failed_symbol_analysis,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    notify_progress,
    resolve_portfolio_stock_concurrency,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    check_uzi_request_control,
)
from domain_packs.finance_ashare.subagents.uzi_recovery import (
    native_recovery,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
)
from research_system.adapters.vendors.uzi_request_timeout import (
    uzi_request_timeout_scope,
)
from research_system.runtime.event_store import record_runtime_failure


@dataclass(frozen=True)
class _Tickers:
    market_router: ModuleType

    def canonical_symbol(self, value: object) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            return ""
        try:
            return str(self.market_router.parse_ticker(normalized).full)
        except (TypeError, ValueError):
            return normalized

    def unique(self, symbols: list[str]) -> list[str]:
        unique_symbols: list[str] = []
        seen_symbols: set[str] = set()
        for symbol in symbols:
            normalized = str(symbol or "").strip()
            if not normalized:
                continue
            canonical = self.canonical_symbol(normalized)
            if canonical in seen_symbols:
                continue
            seen_symbols.add(canonical)
            unique_symbols.append(normalized)
        return unique_symbols


def snapshot_rows_for_symbol(
    snapshot_rows: list[dict[str, object]],
    symbol: str,
) -> list[dict[str, object]]:
    """Keep current-symbol and explicitly unscoped evidence only."""

    initialize_native_imports()
    market_router = importlib.import_module("lib.market_router")

    canonical = _Tickers(market_router).canonical_symbol
    target = canonical(symbol)
    return [
        row
        for row in snapshot_rows
        if isinstance(row, dict)
        and (
            not str(row.get("symbol") or "").strip()
            or canonical(row.get("symbol")) == target
        )
    ]


@dataclass
class PortfolioAnalysis:
    snapshot_rows: list[dict[str, object]]
    selected_profile: str
    selected_school: str | None
    llm_provider: object
    cancellation: Event | None
    deadline_at: float | None
    full_agent_workflow: bool
    auxiliary_inputs: dict[str, dict[str, object]] | None
    execute: Callable[..., dict[str, object]]
    executor: type[ThreadPoolExecutor]
    tickers: _Tickers = field(init=False)
    base_recovery_history: list[dict[str, object]] = field(init=False)
    symbol_progress_callback: ProgressCallback | None = field(init=False)
    stock_count: int = field(init=False)

    def run(
        self,
        symbols: list[str],
        recovery_history: list[dict[str, object]] | None,
        progress_callback: ProgressCallback | None,
    ) -> dict[str, object]:
        self.tickers = _Tickers(importlib.import_module("lib.market_router"))
        self.base_recovery_history = [
            dict(row) for row in parse_records(recovery_history)
        ]
        global_recovery_history = [
            dict(row)
            for row in self.base_recovery_history
            if not str(row.get("symbol") or row.get("ticker") or "").strip()
        ]

        unique_symbols = self.tickers.unique(symbols)
        self.stock_count = len(unique_symbols)
        stock_workers = resolve_portfolio_stock_concurrency(
            self.llm_provider, len(unique_symbols)
        )
        self.symbol_progress_callback = progress_callback
        if stock_workers > 1 and callable(progress_callback):
            progress_lock = Lock()

            def _locked_progress(payload: dict[str, object]) -> None:
                with progress_lock:
                    progress_callback(payload)

            self.symbol_progress_callback = _locked_progress

        results = self._run_stocks(unique_symbols, stock_workers)
        return self._report(results, global_recovery_history)

    def recovery_for_symbol(self, symbol: str) -> list[dict[str, object]]:
        target = self.tickers.canonical_symbol(symbol)
        return [
            dict(row)
            for row in self.base_recovery_history
            if str(row.get("symbol") or row.get("ticker") or "").strip()
            and self.tickers.canonical_symbol(row.get("symbol") or row.get("ticker"))
            == target
        ]

    def auxiliary_for_symbol(self, symbol: str) -> dict[str, object] | None:
        if self.auxiliary_inputs is None:
            return None  # Old manifests preserve their original replay rule.
        target = self.tickers.canonical_symbol(symbol)
        return next(
            (
                value
                for key, value in self.auxiliary_inputs.items()
                if self.tickers.canonical_symbol(key) == target
            ),
            {},
        )

    def root_collection_failed(self, symbol: str) -> bool:
        target = self.tickers.canonical_symbol(symbol)
        return any(
            self.tickers.canonical_symbol(row.get("symbol")) == target
            and parse_mapping(row.get("facts")).get("_uzi_symbol_route_failed") is True
            for row in self.snapshot_rows
            if isinstance(row, dict)
        )

    def _analyze_one_symbol(self, symbol_index: int, symbol: str) -> dict[str, object]:
        check_uzi_request_control(self.cancellation, self.deadline_at)
        notify_progress(
            self.symbol_progress_callback,
            current_action=f"正在准备第 {symbol_index}/{self.stock_count} 只股票的 UZI 证据",
            next_action="执行分段结构化分析",
            progress_percent=2,
            stage="prepare",
            stage_index=symbol_index,
            stage_total=self.stock_count,
        )
        if self.root_collection_failed(symbol):
            return failed_symbol_analysis(
                symbol,
                profile=self.selected_profile,
                failure_type="RootCollectionError",
                recovery_history=self.recovery_for_symbol(symbol),
            )
        try:
            with uzi_request_timeout_scope():
                return self.execute(
                    self.snapshot_rows,
                    symbol,
                    profile=self.selected_profile,
                    school=self.selected_school,
                    llm_provider=self.llm_provider,
                    cancellation=self.cancellation,
                    deadline_at=self.deadline_at,
                    recovery_history=self.recovery_for_symbol(symbol),
                    progress_callback=self.symbol_progress_callback,
                    full_agent_workflow=self.full_agent_workflow,
                    auxiliary_input=self.auxiliary_for_symbol(symbol),
                )
        except Exception as exc:  # noqa: BLE001 - A single symbol cannot discard successful siblings in the portfolio.
            record_runtime_failure("uzi.symbol", exc)
            failure = exc
        if self.cancellation is not None and self.cancellation.is_set():
            raise failure
        return failed_symbol_analysis(
            symbol,
            profile=self.selected_profile,
            exc=failure,
            recovery_history=self.recovery_for_symbol(symbol),
        )

    def _run_stocks(
        self, unique_symbols: list[str], stock_workers: int
    ) -> list[dict[str, object]]:
        if stock_workers <= 1:
            results = [
                self._analyze_one_symbol(symbol_index, symbol)
                for symbol_index, symbol in enumerate(unique_symbols, start=1)
            ]
        else:
            initialize_native_imports()
            ordered_results: list[dict[str, object] | None] = [None] * len(
                unique_symbols
            )
            with self.executor(
                max_workers=stock_workers,
                thread_name_prefix="uzi-stock",
            ) as stock_pool:
                future_to_pos = {
                    stock_pool.submit(
                        copy_context().run,
                        self._analyze_one_symbol,
                        symbol_index,
                        symbol,
                    ): symbol_index - 1
                    for symbol_index, symbol in enumerate(unique_symbols, start=1)
                }
                for future in as_completed(future_to_pos):
                    if self.cancellation is not None and self.cancellation.is_set():
                        for pending in future_to_pos:
                            pending.cancel()
                        raise RuntimeError("uzi_portfolio_cancelled")
                    pos = future_to_pos[future]
                    ordered_results[pos] = future.result()
            results = [row for row in ordered_results if row is not None]
        return results

    def _report(
        self,
        results: list[dict[str, object]],
        global_recovery_history: list[dict[str, object]],
    ) -> dict[str, object]:
        critical = sum(
            int(
                cast(Mapping[str, Any], parse_section(row.get("self_review"))).get(
                    "critical_count"
                )
                or 0
            )
            for row in results
        )
        warnings = sum(
            int(
                cast(Mapping[str, Any], parse_section(row.get("self_review"))).get(
                    "warning_count"
                )
                or 0
            )
            for row in results
        )
        combined_recovery_history: list[dict[str, object]] = []
        seen_recovery_rows: set[str] = set()
        for row in [
            *global_recovery_history,
            *[
                dict(item)
                for result in results
                for item in parse_records(result.get("recovery_history"))
            ],
        ]:
            fingerprint = json.dumps(
                row, ensure_ascii=False, sort_keys=True, default=str
            )
            if fingerprint in seen_recovery_rows:
                continue
            seen_recovery_rows.add(fingerprint)
            combined_recovery_history.append(row)
        successful_count = sum(row.get("report_allowed") is True for row in results)
        quality_status = (
            "available"
            if results
            and successful_count == len(results)
            and all(row.get("quality_status") == "available" for row in results)
            else "degraded"
            if successful_count
            else "quality_gate_blocked"
        )
        content: dict[str, object] = {
            "source_commit": UZI_SOURCE_COMMIT,
            "methodology_version": "3.9.4-source-parity",
            "profile": self.selected_profile,
            "agent_workflow_mode": "full" if self.full_agent_workflow else "profile",
            "school": self.selected_school,
            "results": results,
            "critical_count": critical,
            "warning_count": warnings,
            "report_allowed": bool(results)
            and critical == 0
            and all(row.get("report_allowed") is True for row in results),
            "quality_status": quality_status,
            "recovery_history": combined_recovery_history,
        }
        content["recovery"] = native_recovery(content)
        return content
