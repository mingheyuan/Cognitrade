from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from io import BytesIO
from typing import Any

import akshare as ak
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from domain_packs.finance_ashare.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.skills.fund_snapshot.disclosures import FundDisclosures
from domain_packs.finance_ashare.skills.fund_snapshot.fields import (
    SecurityHolding,
    TargetFund,
)
from domain_packs.finance_ashare.skills.fund_snapshot.sources import FundSources
from research_system.adapters.vendors.akshare_utils import (
    call_with_retry,
)
from research_system.runtime.event_store import record_runtime_failure

# AKShare loaders return tables or raise transport, decoding and column errors.
_FUND_SOURCE_ERRORS = (OSError, ValueError, TypeError, LookupError, RuntimeError, ArithmeticError)

class FundSnapshotSkill(FundSources, FundDisclosures):
    """Collect real fund identity, ranking, NAV risk and disclosed holdings."""

    skill_name = "fund_snapshot_skill"

    def __init__(
        self,
        *,
        fund_master: FundSecurityMaster | None = None,
        open_rank_loader: Callable[[str], Any] | None = None,
        exchange_rank_loader: Callable[[], Any] | None = None,
        nav_loader: Callable[[str], Any] | None = None,
        holdings_loader: Callable[[str, str], Any] | None = None,
        asset_holdings_loader: Callable[[str, str], Any] | None = None,
        target_fund_loader: Callable[[str], Any] | None = None,
        announcement_loader: Callable[[str], Any] | None = None,
        report_pdf_loader: Callable[[str], bytes] | None = None,
        overview_loader: Callable[[str], Any] | None = None,
        achievement_loader: Callable[[str], Any] | None = None,
        manager_tenure_loader: Callable[[str], Any] | None = None,
        scale_history_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self.fund_master = fund_master or FundSecurityMaster()
        self.open_rank_loader = open_rank_loader or (
            lambda category: call_with_retry(
                lambda: ak.fund_open_fund_rank_em(symbol=category),
                retries=2,
                delay_seconds=0.25,
            )
        )
        self.exchange_rank_loader = exchange_rank_loader or (
            lambda: call_with_retry(ak.fund_exchange_rank_em, retries=2, delay_seconds=0.25)
        )
        self.nav_loader = nav_loader or self._load_nav
        self.holdings_loader = holdings_loader or self._load_holdings
        self.asset_holdings_loader = asset_holdings_loader or self._load_asset_holdings
        self.target_fund_loader = target_fund_loader or self._load_target_fund_disclosure
        self.announcement_loader = announcement_loader or (
            lambda code: call_with_retry(
                lambda: ak.fund_announcement_report_em(symbol=code),
                retries=2,
                delay_seconds=0.25,
            )
        )
        self.report_pdf_loader = report_pdf_loader or self._download_report_pdf
        self.overview_loader = overview_loader or self._load_overview
        self.achievement_loader = achievement_loader or self._load_achievement
        self.manager_tenure_loader = manager_tenure_loader or self._load_manager_tenure
        self.scale_history_loader = scale_history_loader or self._load_scale_history

    def run(
        self,
        *,
        query: str,
        fund_codes: list[str] | None = None,
        fund_category: str | None = None,
        candidate_pool_size: int = 8,
        investment_cycle: str,
    ) -> dict[str, Any]:
        if investment_cycle not in {"short_term", "mid_term", "long_term"}:
            raise ValueError("investment_cycle is required; choose short_term, mid_term or long_term")
        category = self.normalize_category(fund_category)
        requested_codes = self._unique_codes(fund_codes) if fund_codes else []
        analysis_mode = "single_fund" if len(requested_codes) == 1 else "comparison"
        limit = max(1, min(int(candidate_pool_size), 20))
        errors: list[dict[str, str]] = []

        try:
            catalog_rows = self.fund_master.rows()
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.catalog", exc)
            catalog_rows = []
            errors.append(self._error("fund_catalog", exc))
        catalog = {str(row.get("fund_code") or ""): row for row in catalog_rows}

        ranking_rows: list[dict[str, Any]] = []
        ranking_sources: list[str] = []
        # Explicit codes can span categories (for example a QDII plus a mixed
        # fund), so query the complete public ranking before filtering by code.
        open_category = "全部" if requested_codes or category == "ETF" else category
        try:
            ranking_rows.extend(self._rows(self.open_rank_loader(open_category)))
            ranking_sources.append(f"akshare.fund_open_fund_rank_em:{open_category}")
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.open_rank", exc)
            errors.append(self._error("open_fund_ranking", exc))
        if category in {"ETF", "LOF"} or requested_codes:
            try:
                ranking_rows.extend(self._rows(self.exchange_rank_loader()))
                ranking_sources.append("akshare.fund_exchange_rank_em")
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.exchange_rank", exc)
                errors.append(self._error("exchange_fund_ranking", exc))

        candidates = self._select_candidates(
            ranking_rows,
            catalog=catalog,
            requested_codes=requested_codes,
            category=category,
            limit=limit,
            investment_cycle=investment_cycle,
        )
        if requested_codes:
            ranked_codes = {row["fund_code"] for row in candidates}
            for code in requested_codes:
                if code in ranked_codes:
                    continue
                identity = catalog.get(code, {})
                candidates.append(
                    {
                        "fund_code": code,
                        "fund_name": identity.get("fund_name") or code,
                        "fund_type": identity.get("fund_type"),
                        "as_of": None,
                        "unit_nav": None,
                        "accumulated_nav": None,
                        "returns_pct": {},
                        "fee_pct": None,
                        "ranking_source": None,
                        "data_gap": ["fund_ranking_missing"],
                    }
                )

        enriched: list[dict[str, Any]] = []
        fund_source_refs: list[dict[str, str | None]] = []
        for candidate in candidates[:limit]:
            code = str(candidate["fund_code"])
            row: dict[str, Any] = dict(candidate)
            row_errors: list[str] = []
            try:
                # The ranking feed exposes a real trailing-three-year return when
                # the fund has enough history.  Younger funds do not have that
                # field, so retain their complete observed NAV history for the
                # since-inception annualized-return fallback instead of applying
                # the normal three-year observation cap.
                has_three_year_return = "year_3" in candidate["returns_pct"]
                nav_rows = self._normalize_nav(
                    self.nav_loader(code),
                    max_rows=756 if has_three_year_return else None,
                )
                row["nav_history"] = nav_rows
                row["risk"] = self._risk_metrics(nav_rows)
                if not nav_rows:
                    row_errors.append("nav_history_missing")
                else:
                    fund_source_refs.append(
                        {
                            "type": "fund_nav",
                            "provider": "eastmoney_via_akshare",
                            "id": f"akshare.fund_open_fund_info_em:{code}",
                        }
                    )
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.nav", exc)
                row["nav_history"] = []
                row["risk"] = {}
                row_errors.append("nav_history_unavailable")
                errors.append(self._error(f"nav:{code}", exc))
            try:
                holdings_payload = self._latest_holdings(
                    code,
                    is_fund_of_funds=self._is_fund_of_funds(row),
                )
                errors.extend(holdings_payload.pop("_provider_errors", []))
                row.update(holdings_payload)
                coverage = dict(row.get("holdings_coverage") or {})
                if coverage.get("asset_allocation") != "available":
                    row_errors.append("asset_allocation_missing")
                if coverage.get("direct_equity") == "unavailable":
                    row_errors.append("direct_equity_holdings_missing")
                if coverage.get("bond") == "unavailable":
                    row_errors.append("bond_holdings_missing")
                if coverage.get("target_fund") == "unavailable":
                    row_errors.append("target_fund_holdings_unavailable")
                if coverage.get("lookthrough") == "unavailable":
                    row_errors.append("target_fund_lookthrough_unavailable")
                if row.get("top_holdings"):
                    fund_source_refs.append(
                        {
                            "type": "fund_direct_equity_holdings",
                            "provider": "eastmoney",
                            "id": f"eastmoney.fund_archives:{code}:{row.get('holdings_period') or 'latest'}",
                        }
                    )
                if row.get("asset_allocation"):
                    fund_source_refs.append(
                        {
                            "type": "fund_asset_allocation",
                            "provider": "danjuan_public_http",
                            "id": f"danjuan.fund_asset_percent:{code}:{row.get('asset_allocation_period') or 'latest'}",
                        }
                    )
                if row.get("bond_holdings"):
                    fund_source_refs.append(
                        {
                            "type": "fund_bond_holdings",
                            "provider": "danjuan_public_http",
                            "id": f"danjuan.fund_asset_percent:{code}:{row.get('asset_allocation_period') or 'latest'}",
                        }
                    )
                if row.get("target_fund_holdings") and row.get("target_fund_source_ref"):
                    fund_source_refs.append(
                        {
                            "type": "fund_target_disclosure",
                            "provider": "eastmoney_official_report",
                            "id": str(row["target_fund_source_ref"]),
                            "published_at": row.get("target_fund_published_at"),
                        }
                    )
                if row.get("lookthrough_holdings"):
                    target_code = str(row["target_fund_holdings"][0].get("code") or "")
                    fund_source_refs.append(
                        {
                            "type": "fund_target_etf_holdings",
                            "provider": "eastmoney",
                            "id": f"eastmoney.fund_archives:{target_code}:{row.get('lookthrough_period') or 'latest'}",
                        }
                    )
            except Exception as exc:  # noqa: BLE001 - One holding collection task cannot erase another fund.
                record_runtime_failure("fund.holdings", exc)
                row.update(self._empty_holdings(is_fund_of_funds=self._is_fund_of_funds(row)))
                row_errors.append("fund_holdings_unavailable")
                errors.append(self._error(f"holdings:{code}", exc))
            try:
                overview = self._normalize_overview(self.overview_loader(code))
                row["fund_overview"] = overview
                row["benchmark_definition"] = overview.get("benchmark_definition")
                if not overview:
                    row_errors.append("fund_overview_missing")
                else:
                    fund_source_refs.append(
                        {
                            "type": "fund_overview",
                            "provider": "danjuan_via_akshare",
                            "id": f"akshare.fund_individual_basic_info_xq:{code}",
                        }
                    )
                if not row.get("benchmark_definition"):
                    row_errors.append("benchmark_definition_missing")
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.overview", exc)
                row.update({"fund_overview": {}, "benchmark_definition": None})
                row_errors.extend(["fund_overview_unavailable", "benchmark_definition_missing"])
                errors.append(self._error(f"overview:{code}", exc))
            try:
                performance = self._normalize_achievement(self.achievement_loader(code))
                row["benchmark_performance"] = performance
                if not performance:
                    row_errors.append("benchmark_performance_missing")
                else:
                    fund_source_refs.append(
                        {
                            "type": "fund_benchmark_performance",
                            "provider": "danjuan_public_http",
                            "id": f"danjuan.fund_achievement:{code}",
                        }
                    )
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.benchmark", exc)
                row["benchmark_performance"] = []
                row_errors.append("benchmark_performance_unavailable")
                errors.append(self._error(f"benchmark:{code}", exc))
            try:
                manager_tenures = self._normalize_manager_tenures(
                    self.manager_tenure_loader(code)
                )
                row["manager_tenures"] = manager_tenures
                if not manager_tenures:
                    row_errors.append("manager_tenure_history_missing")
                else:
                    fund_source_refs.append(
                        {
                            "type": "fund_manager_tenure",
                            "provider": "eastmoney",
                            "id": f"eastmoney.fund_manager_tenure:{code}",
                        }
                    )
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.tenure", exc)
                row["manager_tenures"] = []
                row_errors.append("manager_tenure_history_unavailable")
                errors.append(self._error(f"manager_tenure:{code}", exc))
            try:
                scale_history = self._normalize_scale_history(
                    self.scale_history_loader(code)
                )
                row["scale_history"] = scale_history
                row["scale_change"] = self._scale_change(scale_history)
                if not scale_history:
                    row_errors.append("fund_scale_history_missing")
                else:
                    fund_source_refs.append(
                        {
                            "type": "fund_scale_history",
                            "provider": "eastmoney",
                            "id": f"eastmoney.fund_scale_history:{code}",
                        }
                    )
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.scale", exc)
                row.update({"scale_history": [], "scale_change": {}})
                row_errors.append("fund_scale_history_unavailable")
                errors.append(self._error(f"scale_history:{code}", exc))
            row["data_gap"] = list(dict.fromkeys([*list(row.get("data_gap") or []), *row_errors]))
            row["quality_status"] = "degraded" if row["data_gap"] else "available"
            enriched.append(row)

        available = bool(enriched)
        quality_status = (
            "data_gap"
            if not available
            else "degraded"
            if errors or any(row.get("data_gap") for row in enriched)
            else "available"
        )
        return {
            "query": query,
            "analysis_mode": analysis_mode,
            "fund_codes": [str(row.get("fund_code") or "") for row in enriched],
            "fund_category": category,
            "investment_cycle": investment_cycle,
            "candidate_pool_size": limit,
            "funds": enriched,
            "quality_status": quality_status,
            "data_gap": ["fund_candidates_unavailable"] if not available else [],
            "provider_errors": errors,
            "source_refs": [
                *(
                    [
                        {
                            "type": "fund_catalog",
                            "provider": "eastmoney_via_akshare",
                            "id": "akshare.fund_name_em",
                        }
                    ]
                    if catalog_rows
                    else []
                ),
                *[
                    {
                        "type": "fund_ranking",
                        "provider": "eastmoney_via_akshare",
                        "id": source,
                    }
                    for source in ranking_sources
                ],
                *fund_source_refs,
            ],
            "retrieved_at": datetime.now(UTC).isoformat(),
        }

    def run_holdings_as_of(
        self,
        *,
        fund_code: str,
        as_of_date: date,
        query: str | None = None,
        investment_cycle: str = "long_term",
        cancellation: Any | None = None,
    ) -> dict[str, Any]:
        """Reconstruct only the disclosed holdings visible by ``as_of_date``.

        This deliberately avoids the regular fund-ranking/NAV workflow: those
        endpoints are current-state feeds and must not be mixed into a
        historical parent holding slot.  Historical rows are accepted only
        when a matching, pre-cutoff official periodic report supplies a stable
        report URL and publication date.
        """

        if investment_cycle not in {"short_term", "mid_term", "long_term"}:
            raise ValueError(
                "investment_cycle is required; choose short_term, mid_term or long_term"
            )
        code = FundSecurityMaster.normalize_code(fund_code)
        if not code:
            raise ValueError("fund_code must be a six-digit public-fund code")
        target_date = self._calendar_date(as_of_date)
        if target_date is None:
            raise ValueError("as_of_date must be a valid date")
        if target_date > datetime.now(UTC).date():
            raise ValueError("as_of_date cannot be in the future")
        if cancellation is not None and cancellation.is_set():
            raise RuntimeError("fund holdings reconstruction cancelled")

        provider_errors: list[dict[str, Any]] = []
        identity: dict[str, Any] = {}
        try:
            identity = next(
                (
                    dict(row)
                    for row in self.fund_master.rows()
                    if str(row.get("fund_code") or "") == code
                ),
                {},
            )
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.historical_catalog", exc)
            provider_errors.append(
                self._historical_error(f"fund_catalog:{code}", exc, retryable=True)
            )

        candidate: dict[str, Any] = {
            "fund_code": code,
            "fund_name": str(identity.get("fund_name") or code),
            "fund_type": identity.get("fund_type"),
        }
        is_fund_of_funds = self._is_fund_of_funds(candidate)
        holdings = self._historical_holdings(
            code,
            as_of_date=target_date,
            is_fund_of_funds=is_fund_of_funds,
            cancellation=cancellation,
        )
        provider_errors.extend(list(holdings.pop("_provider_errors", [])))
        source_refs = list(holdings.pop("_source_refs", []))
        candidate.update(holdings)

        required_rows = (
            list(candidate.get("lookthrough_holdings") or [])
            if is_fund_of_funds
            else list(candidate.get("top_holdings") or [])
        )
        row_gaps: list[str] = []
        if len(required_rows) < 10:
            row_gaps.append("historical_top10_holdings_unavailable")
        if is_fund_of_funds and not candidate.get("target_fund_holdings"):
            row_gaps.append("historical_target_fund_disclosure_unavailable")
        if not source_refs:
            row_gaps.append("historical_publication_proof_unavailable")
        candidate["data_gap"] = list(dict.fromkeys(row_gaps))
        candidate["quality_status"] = "degraded" if row_gaps else "available"

        retryable_gap = bool(row_gaps) and any(
            error.get("retryable") is True for error in provider_errors
        )
        return {
            "query": query or f"重建基金 {code} 在 {target_date.isoformat()} 可见的前十大持仓",
            "analysis_mode": "single_fund",
            "fund_codes": [code],
            "fund_category": identity.get("fund_type"),
            "investment_cycle": investment_cycle,
            "candidate_pool_size": 1,
            "funds": [candidate],
            "quality_status": "degraded" if row_gaps or provider_errors else "available",
            "data_gap": list(row_gaps),
            "provider_errors": provider_errors,
            "source_refs": source_refs,
            "historical_reconstruction": {
                "requested_as_of_date": target_date.isoformat(),
                "selection_rule": "latest_matching_periodic_report_published_by_cutoff",
                "proof_requirement": "official_report_publication_and_stable_content_ref",
                "retryable": retryable_gap,
            },
            # This is the real acquisition time.  The adapter may classify the
            # result as Grade B, but must never backdate this observation.
            "retrieved_at": datetime.now(UTC).isoformat(),
        }

    def _latest_holdings(
        self,
        code: str,
        *,
        is_fund_of_funds: bool,
    ) -> dict[str, Any]:
        direct_equities, direct_period, provider_errors = self._latest_direct_equity_holdings(code)

        asset_allocation: list[dict[str, Any]] = []
        asset_period: str | None = None
        asset_stocks: list[SecurityHolding] = []
        bond_holdings: list[SecurityHolding] = []
        for report_date in self._asset_report_dates(direct_period):
            try:
                asset_allocation, asset_stocks, bond_holdings, asset_period = self._normalize_asset_holdings(
                    self.asset_holdings_loader(code, report_date)
                )
                if asset_allocation:
                    break
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.asset_holdings", exc)
                provider_errors.append(
                    self._error(f"asset_holdings:{code}:{report_date}", exc)
                )

        if not direct_equities and asset_stocks:
            # Keep a bounded disclosure superset so the strict parent adapter
            # can skip unsupported/duplicate rows and still select ten A-shares.
            direct_equities = asset_stocks[:20]
            direct_period = asset_period
        weights = [
            weight
            for row in direct_equities[:10]
            if (weight := row["weight_pct"]) is not None
        ]
        allocation_weights = {
            str(row.get("asset_type") or ""): self._numeric(row.get("weight_pct"))
            for row in asset_allocation
        }
        stock_weight = allocation_weights.get("stock")
        bond_weight = allocation_weights.get("bond")
        direct_status = (
            "available"
            if direct_equities
            else "not_applicable"
            if stock_weight == 0
            else "unavailable"
        )
        bond_status = (
            "available"
            if bond_holdings
            else "not_applicable"
            if bond_weight == 0
            else "unavailable"
        )
        target_fund_holdings: list[TargetFund] = []
        lookthrough_holdings: list[dict[str, Any]] = []
        target_fund_period: str | None = None
        target_fund_source_ref: str | None = None
        target_fund_published_at: str | None = None
        lookthrough_period: str | None = None
        target_status = "unavailable" if is_fund_of_funds else "not_applicable"
        lookthrough_status = target_status
        if is_fund_of_funds:
            try:
                target = self._normalize_target_fund(self.target_fund_loader(code))
                if target:
                    target_fund_holdings = [target]
                    target_status = "available"
                    target_fund_period = target.get("report_date")
                    target_fund_source_ref = target.get("source_ref")
                    target_fund_published_at = target.get("published_at")
                    target_code = target["code"]
                    rows, period, target_errors = self._latest_direct_equity_holdings(target_code)
                    provider_errors.extend(target_errors)
                    lookthrough_holdings = [
                        {
                            **row,
                            "security_type": "equity",
                            "effective_weight_pct": (
                                round(
                                    float(fund_weight)
                                    * float(stock_weight_pct)
                                    / 100.0,
                                    6,
                                )
                                if (fund_weight := target.get("weight_pct")) is not None
                                and (stock_weight_pct := row["weight_pct"]) is not None
                                else None
                            ),
                        }
                        for row in rows[:20]
                    ]
                    lookthrough_period = period
                    lookthrough_status = "available" if lookthrough_holdings else "unavailable"
                    asset_allocation = self._split_target_fund_allocation(
                        asset_allocation,
                        target,
                    )
            except Exception as exc:  # noqa: BLE001 - One target fund has its own disclosure and source references.
                record_runtime_failure("fund.target_disclosure", exc)
                provider_errors.append(self._error(f"target_fund_disclosure:{code}", exc))
        return {
            "top_holdings": direct_equities,
            "holdings_period": direct_period or asset_period,
            "top10_concentration_pct": round(sum(weights), 4) if weights else None,
            "holdings_source": "eastmoney_and_danjuan_public_disclosures",
            "asset_allocation": asset_allocation,
            "asset_allocation_period": asset_period,
            "bond_holdings": bond_holdings,
            "target_fund_holdings": target_fund_holdings,
            "target_fund_period": target_fund_period,
            "target_fund_source_ref": target_fund_source_ref,
            "target_fund_published_at": target_fund_published_at,
            "lookthrough_holdings": lookthrough_holdings,
            "lookthrough_period": lookthrough_period,
            "holdings_coverage": {
                "asset_allocation": "available" if asset_allocation else "unavailable",
                "direct_equity": direct_status,
                "bond": bond_status,
                "target_fund": target_status,
                "lookthrough": lookthrough_status,
                "is_fund_of_funds": is_fund_of_funds,
            },
            "_provider_errors": provider_errors,
        }

    def _historical_holdings(
        self,
        code: str,
        *,
        as_of_date: date,
        is_fund_of_funds: bool,
        cancellation: Any | None,
    ) -> dict[str, Any]:
        provider_errors: list[dict[str, Any]] = []
        source_refs: list[dict[str, Any]] = []
        direct_equities: list[SecurityHolding] = []
        direct_period: str | None = None
        holdings_published_at: str | None = None
        target_fund_holdings: list[TargetFund] = []
        target_fund_period: str | None = None
        target_fund_source_ref: str | None = None
        target_fund_published_at: str | None = None
        lookthrough_holdings: list[dict[str, Any]] = []
        lookthrough_period: str | None = None
        lookthrough_published_at: str | None = None

        if is_fund_of_funds:
            target, parent_ref, parent_errors = self._historical_target_fund(
                code,
                as_of_date=as_of_date,
                cancellation=cancellation,
            )
            provider_errors.extend(parent_errors)
            if target:
                target_fund_holdings = [target]
                target_fund_period = target.get("report_date")
                target_fund_source_ref = target.get("source_ref")
                target_fund_published_at = target.get("published_at")
                if parent_ref:
                    source_refs.append(parent_ref)
                target_code = target["code"]
                rows, period, target_ref, target_errors = (
                    self._historical_direct_equity_holdings(
                        target_code,
                        as_of_date=as_of_date,
                        source_type="fund_target_etf_holdings",
                        cancellation=cancellation,
                    )
                )
                provider_errors.extend(target_errors)
                if target_ref:
                    source_refs.append(target_ref)
                    lookthrough_published_at = str(
                        target_ref.get("published_at") or ""
                    ) or None
                lookthrough_period = period
                lookthrough_holdings = [
                    {
                        **row,
                        "security_type": "equity",
                        "effective_weight_pct": (
                            round(
                                float(fund_weight)
                                * float(stock_weight_pct)
                                / 100.0,
                                6,
                            )
                            if (fund_weight := target.get("weight_pct")) is not None
                            and (stock_weight_pct := row["weight_pct"]) is not None
                            else None
                        ),
                    }
                    for row in rows[:20]
                ]
        else:
            (
                direct_equities,
                direct_period,
                direct_ref,
                direct_errors,
            ) = self._historical_direct_equity_holdings(
                code,
                as_of_date=as_of_date,
                source_type="fund_direct_equity_holdings",
                cancellation=cancellation,
            )
            provider_errors.extend(direct_errors)
            if direct_ref:
                source_refs.append(direct_ref)
                holdings_published_at = str(
                    direct_ref.get("published_at") or ""
                ) or None

        weights = [
            weight
            for row in direct_equities[:10]
            if (weight := row["weight_pct"]) is not None
        ]
        return {
            "top_holdings": direct_equities,
            "holdings_period": direct_period,
            "holdings_published_at": holdings_published_at,
            "top10_concentration_pct": round(sum(weights), 4) if weights else None,
            "holdings_source": "eastmoney_official_periodic_reports",
            "asset_allocation": [],
            "asset_allocation_period": None,
            "bond_holdings": [],
            "target_fund_holdings": target_fund_holdings,
            "target_fund_period": target_fund_period,
            "target_fund_source_ref": target_fund_source_ref,
            "target_fund_published_at": target_fund_published_at,
            "lookthrough_holdings": lookthrough_holdings,
            "lookthrough_period": lookthrough_period,
            "lookthrough_published_at": lookthrough_published_at,
            "holdings_coverage": {
                "asset_allocation": "not_requested",
                "direct_equity": (
                    "not_applicable"
                    if is_fund_of_funds
                    else "available"
                    if direct_equities
                    else "unavailable"
                ),
                "bond": "not_requested",
                "target_fund": (
                    "available"
                    if target_fund_holdings
                    else "unavailable"
                    if is_fund_of_funds
                    else "not_applicable"
                ),
                "lookthrough": (
                    "available"
                    if lookthrough_holdings
                    else "unavailable"
                    if is_fund_of_funds
                    else "not_applicable"
                ),
                "is_fund_of_funds": is_fund_of_funds,
            },
            "_source_refs": source_refs,
            "_provider_errors": provider_errors,
        }

    def _historical_direct_equity_holdings(
        self,
        code: str,
        *,
        as_of_date: date,
        source_type: str,
        cancellation: Any | None,
    ) -> tuple[
        list[SecurityHolding],
        str | None,
        dict[str, Any] | None,
        list[dict[str, Any]],
    ]:
        errors: list[dict[str, Any]] = []
        try:
            reports = self._periodic_report_refs(code, as_of_date=as_of_date)
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.holding_reports", exc)
            return [], None, None, [
                self._historical_error(f"fund_reports:{code}", exc, retryable=True)
            ]
        if not reports:
            errors.append(
                {
                    "stage": f"historical_publication_proof:{code}",
                    "error_type": "MatchingOfficialReportUnavailable",
                    "retryable": False,
                }
            )
            return [], None, None, errors

        # The selection rule is lexicographically latest period/publication.
        # Once chosen, this report is authoritative: failure must be surfaced,
        # never hidden by silently using an older disclosure.
        report = reports[0]
        period_end = report["period_end"]
        if cancellation is not None and cancellation.is_set():
            raise RuntimeError("fund holdings reconstruction cancelled")
        try:
            payload = self.holdings_loader(code, str(period_end.year))
            periods = self._normalize_holding_periods(payload)
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.holding_periods", exc)
            errors.append(
                self._historical_error(
                    f"direct_equity_holdings:{code}:{period_end.year}",
                    exc,
                    retryable=True,
                )
            )
            return [], None, None, errors
        holding_period = next(
            (
                (label, rows)
                for candidate_end, label, rows in periods
                if candidate_end == period_end and rows
            ),
            None,
        )
        if holding_period is None:
            errors.append(
                {
                    "stage": f"historical_holdings_period:{code}:{period_end.isoformat()}",
                    "error_type": "MatchingHoldingsPeriodUnavailable",
                    "retryable": False,
                }
            )
            return [], None, None, errors
        source_ref = str(report["content_ref"])
        try:
            pdf_bytes = self.report_pdf_loader(source_ref)
            if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b"%PDF"):
                raise ValueError("official periodic report is not a PDF")
        except Exception as exc:  # noqa: BLE001 - Browser and HTTP download errors belong to the requested disclosure.
            record_runtime_failure("fund.report_pdf", exc)
            errors.append(
                self._historical_error(
                    f"fund_report_pdf:{code}:{report['report_id']}",
                    exc,
                    retryable=True,
                )
            )
            return [], None, None, errors
        try:
            self._verify_holdings_against_report(
                holding_period[1][:20],
                pdf_bytes=pdf_bytes,
                period_end=period_end,
                fund_code=code,
            )
        except (PyPdfError, ValueError, TypeError, LookupError, OSError, ArithmeticError) as exc:  # A malformed report cannot verify the selected period or holdings.
            record_runtime_failure("fund.verify_pdf", exc)
            errors.append(
                self._historical_error(
                    f"fund_report_holdings_mismatch:{code}:{report['report_id']}",
                    exc,
                    retryable=False,
                )
            )
            return [], None, None, errors
        label, rows = holding_period
        proof = {
            "type": source_type,
            "provider": "eastmoney_official_report",
            "id": source_ref,
            "content_ref": source_ref,
            "content_hash": hashlib.sha256(pdf_bytes).hexdigest(),
            "immutable_proof": True,
            "published_at": report["published_at"],
            "period_end": period_end.isoformat(),
            "report_id": report["report_id"],
        }
        return rows[:20], label, proof, errors

    @classmethod
    def _verify_holdings_against_report(
        cls,
        rows: Sequence[Mapping[str, object]],
        *,
        pdf_bytes: bytes,
        period_end: date,
        fund_code: str,
    ) -> None:
        """Bind archive rows to the downloaded official report, or fail closed."""

        cls._verify_report_rows(
            rows,
            text=cls._report_text(pdf_bytes),
            period_end=period_end,
            fund_code=fund_code,
        )

    @staticmethod
    def _report_text(pdf_bytes: bytes) -> str:
        reader = PdfReader(BytesIO(pdf_bytes), strict=False)
        return "\n".join(page.extract_text() or "" for page in reader.pages)

    def _historical_target_fund(
        self,
        code: str,
        *,
        as_of_date: date,
        cancellation: Any | None,
    ) -> tuple[TargetFund, dict[str, Any] | None, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        try:
            reports = self._periodic_report_refs(code, as_of_date=as_of_date)
        except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
            record_runtime_failure("fund.target_reports", exc)
            return {}, None, [
                self._historical_error(f"fund_reports:{code}", exc, retryable=True)
            ]
        if not reports:
            errors.append(
                {
                    "stage": f"historical_target_fund_proof:{code}",
                    "error_type": "MatchingOfficialReportUnavailable",
                    "retryable": False,
                }
            )
            return {}, None, errors
        report = reports[0]
        if cancellation is not None and cancellation.is_set():
            raise RuntimeError("fund holdings reconstruction cancelled")
        source_ref = str(report["content_ref"])
        try:
            pdf_bytes = self.report_pdf_loader(source_ref)
            if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b"%PDF"):
                raise ValueError("official periodic report is not a PDF")
        except Exception as exc:  # noqa: BLE001 - Report download is an independent browser or HTTP request.
            record_runtime_failure("fund.target_pdf", exc)
            errors.append(
                self._historical_error(
                    f"target_fund_report_pdf:{code}:{report['report_id']}",
                    exc,
                    retryable=True,
                )
            )
            return {}, None, errors
        try:
            text = self._report_text(pdf_bytes)
            self._verify_report_fund_code(text, code)
            target = self._parse_target_fund_report(
                text,
                report_id=str(report["report_id"]),
                source_ref=source_ref,
            )
        except (PyPdfError, ValueError, TypeError, LookupError, OSError, ArithmeticError) as exc:  # Malformed PDF or target identity invalidates this disclosure only.
            record_runtime_failure("fund.parse_target", exc)
            errors.append(
                self._historical_error(
                    f"target_fund_report_parse:{code}:{report['report_id']}",
                    exc,
                    retryable=False,
                )
            )
            return {}, None, errors
        target_period = self._calendar_date(target.get("report_date"))
        if (
            not target
            or target_period is None
            or target_period != report["period_end"]
        ):
            errors.append(
                {
                    "stage": f"target_fund_report_content:{code}:{report['report_id']}",
                    "error_type": "TargetFundDisclosureUnsupported",
                    "retryable": False,
                }
            )
            return {}, None, errors
        target.update(
            {
                "published_at": report["published_at"],
                "content_hash": hashlib.sha256(pdf_bytes).hexdigest(),
            }
        )
        proof = {
            "type": "fund_target_disclosure",
            "provider": "eastmoney_official_report",
            "id": source_ref,
            "content_ref": source_ref,
            "content_hash": target["content_hash"],
            "immutable_proof": True,
            "published_at": report["published_at"],
            "period_end": report["period_end"].isoformat(),
            "report_id": report["report_id"],
        }
        return self._normalize_target_fund(target), proof, errors

    @classmethod
    def _normalize_holding_periods(
        cls,
        payload: Any,
    ) -> list[tuple[date, str, list[SecurityHolding]]]:
        groups: list[tuple[str, list[dict[str, Any]]]] = []
        if isinstance(payload, list) and payload and all(
            isinstance(item, dict) and "rows" in item for item in payload
        ):
            groups = [
                (
                    str(item.get("period") or "").strip(),
                    [dict(row) for row in list(item.get("rows") or []) if isinstance(row, dict)],
                )
                for item in payload
            ]
        else:
            raw_rows = cls._rows(payload)
            labels = list(
                dict.fromkeys(
                    str(row.get("季度") or "").strip()
                    for row in raw_rows
                    if str(row.get("季度") or "").strip()
                )
            )
            groups = [
                (
                    label,
                    [row for row in raw_rows if str(row.get("季度") or "").strip() == label],
                )
                for label in labels
            ]
        output: list[tuple[date, str, list[SecurityHolding]]] = []
        for label, raw_rows in groups:
            period_end = cls._holding_period_end(label)
            if period_end is None:
                continue
            normalized, _period = cls._normalize_holdings(
                [{"period": label, "rows": raw_rows}]
            )
            if normalized:
                output.append((period_end, label, normalized))
        output.sort(key=lambda item: item[0], reverse=True)
        return output

    def _latest_direct_equity_holdings(
        self,
        code: str,
    ) -> tuple[list[SecurityHolding], str | None, list[dict[str, str]]]:
        errors: list[dict[str, str]] = []
        current_year = datetime.now(UTC).year
        for year in (
            str(current_year),
            str(current_year - 1),
            str(current_year - 2),
        ):
            try:
                payload = self.holdings_loader(code, year)
                rows, period = self._normalize_holdings(payload)
                if rows:
                    return rows[:20], period, errors
            except _FUND_SOURCE_ERRORS as exc:  # Record this source failure separately from valid fields and other funds.
                record_runtime_failure("fund.equity_holdings", exc)
                errors.append(self._error(f"direct_equity_holdings:{code}:{year}", exc))
        return [], None, errors

    @classmethod
    def _split_target_fund_allocation(
        cls,
        rows: list[dict[str, Any]],
        target: TargetFund,
    ) -> list[dict[str, Any]]:
        weight = cls._numeric(target.get("weight_pct"))
        if weight is None:
            return rows
        output: list[dict[str, Any]] = [
            {
                "asset_type": "fund",
                "label": "目标 ETF",
                "weight_pct": weight,
            }
        ]
        for row in rows:
            item = dict(row)
            if item.get("asset_type") == "other":
                other_weight = cls._numeric(item.get("weight_pct"))
                if other_weight is not None and other_weight >= weight:
                    item["label"] = "其他资产（扣除目标 ETF）"
                    item["weight_pct"] = round(other_weight - weight, 6)
            output.append(item)
        return output

    @staticmethod
    def _empty_holdings(*, is_fund_of_funds: bool) -> dict[str, Any]:
        target_status = "unavailable" if is_fund_of_funds else "not_applicable"
        return {
            "top_holdings": [],
            "holdings_period": None,
            "top10_concentration_pct": None,
            "holdings_source": "unavailable",
            "asset_allocation": [],
            "asset_allocation_period": None,
            "bond_holdings": [],
            "target_fund_holdings": [],
            "target_fund_period": None,
            "target_fund_source_ref": None,
            "target_fund_published_at": None,
            "lookthrough_holdings": [],
            "lookthrough_period": None,
            "holdings_coverage": {
                "asset_allocation": "unavailable",
                "direct_equity": "unavailable",
                "bond": "unavailable",
                "target_fund": target_status,
                "lookthrough": target_status,
                "is_fund_of_funds": is_fund_of_funds,
            },
        }

    @staticmethod
    def _is_fund_of_funds(row: dict[str, Any]) -> bool:
        text = f"{row.get('fund_name') or ''} {row.get('fund_type') or ''}".casefold()
        return "联接" in text or "fof" in text

    @classmethod
    def _load_target_fund_disclosure(cls, code: str) -> TargetFund:
        announcements = call_with_retry(
            lambda: ak.fund_announcement_report_em(symbol=code),
            retries=2,
            delay_seconds=0.25,
        )
        rows = cls._rows(announcements)
        reports = [
            row
            for row in rows
            if str(row.get("报告ID") or "").strip()
            and "报告" in str(row.get("公告标题") or "")
        ]
        reports.sort(
            key=lambda row: str(row.get("公告日期") or ""),
            reverse=True,
        )
        for report in reports[:8]:
            report_id = str(report.get("报告ID") or "").strip()
            source_ref = f"https://pdf.dfcfw.com/pdf/H2_{report_id}_1.pdf"
            pdf_bytes = cls._download_report_pdf(source_ref)
            text = cls._report_text(pdf_bytes)
            target = cls._parse_target_fund_report(
                text,
                report_id=report_id,
                source_ref=source_ref,
            )
            if target:
                target["published_at"] = cls._date_value(report.get("公告日期"))
                return target
        return {}

__all__ = ["FundSnapshotSkill"]
