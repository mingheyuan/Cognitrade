from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import BytesIO
from typing import Any

import akshare as ak
from pypdf import PdfReader

from domain_packs.finance_ashare.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.skills.fund_snapshot.fields import (
    FundCandidate,
    TargetFund,
)
from domain_packs.finance_ashare.skills.fund_snapshot.holdings import (
    FUND_SOURCE_ERRORS,
    CurrentHoldings,
    FundHoldings,
    HistoricalHoldings,
)
from domain_packs.finance_ashare.skills.fund_snapshot.sources import FundSources
from research_system.adapters.vendors.akshare_utils import (
    call_with_retry,
)
from research_system.runtime.event_store import record_runtime_failure


@dataclass
class _FundDetails:
    row: dict[str, object]
    code: str
    errors: list[dict[str, str]]
    refs: list[dict[str, str | None]]
    gaps: list[str] = field(default_factory=list)


class FundSnapshotSkill(FundSources, FundHoldings):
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

        candidates, ranking_sources, has_catalog = self._rank_funds(
            requested_codes, category, limit, investment_cycle, errors
        )
        enriched: list[dict[str, object]] = []
        fund_source_refs: list[dict[str, str | None]] = []
        for candidate in candidates[:limit]:
            details = _FundDetails(dict(candidate), candidate["fund_code"], errors, fund_source_refs)
            self._include_nav(details, "year_3" in candidate["returns_pct"])
            self._include_holdings(details)
            self._include_benchmark(details)
            self._include_tenure_and_scale(details)
            details.row["data_gap"] = list(dict.fromkeys([*candidate["data_gap"], *details.gaps]))
            details.row["quality_status"] = "degraded" if details.row["data_gap"] else "available"
            enriched.append(details.row)
        available = bool(enriched)
        quality_status = (
            "data_gap"
            if not available
            else "degraded"
            if errors or any(row["data_gap"] for row in enriched)
            else "available"
        )
        return {
            "query": query,
            "analysis_mode": analysis_mode,
            "fund_codes": [row["fund_code"] for row in enriched],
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
                    if has_catalog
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

    def _rank_funds(
        self,
        requested_codes: list[str],
        category: str,
        limit: int,
        investment_cycle: str,
        errors: list[dict[str, str]],
    ) -> tuple[list[FundCandidate], list[str], bool]:
        try:
            catalog_rows = self.fund_master.rows()
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.catalog", exc)
            catalog_rows = []
            errors.append(self._error("fund_catalog", exc))
        catalog = {str(row.get("fund_code") or ""): row for row in catalog_rows}

        ranking_rows: list[dict[str, object]] = []
        ranking_sources: list[str] = []
        # Explicit codes can span categories (for example a QDII plus a mixed
        # fund), so query the complete public ranking before filtering by code.
        open_category = "全部" if requested_codes or category == "ETF" else category
        try:
            ranking_rows.extend(self._rows(self.open_rank_loader(open_category)))
            ranking_sources.append(f"akshare.fund_open_fund_rank_em:{open_category}")
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.open_rank", exc)
            errors.append(self._error("open_fund_ranking", exc))
        if category in {"ETF", "LOF"} or requested_codes:
            try:
                ranking_rows.extend(self._rows(self.exchange_rank_loader()))
                ranking_sources.append("akshare.fund_exchange_rank_em")
            except FUND_SOURCE_ERRORS as exc:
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
        return candidates, ranking_sources, bool(catalog_rows)

    def _include_nav(self, details: _FundDetails, has_three_year_return: bool) -> None:
        code, row = details.code, details.row
        # Funds without a three-year return use their full observed history for annualization.
        try:
            nav_rows = self._normalize_nav(
                self.nav_loader(code),
                max_rows=756 if has_three_year_return else None,
            )
            row["nav_history"] = nav_rows
            row["risk"] = self._risk_metrics(nav_rows)
            if not nav_rows:
                details.gaps.append("nav_history_missing")
            else:
                details.refs.append(
                    {
                        "type": "fund_nav",
                        "provider": "eastmoney_via_akshare",
                        "id": f"akshare.fund_open_fund_info_em:{code}",
                    }
                )
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.nav", exc)
            row["nav_history"] = []
            row["risk"] = {}
            details.gaps.append("nav_history_unavailable")
            details.errors.append(self._error(f"nav:{code}", exc))

    def _include_holdings(self, details: _FundDetails) -> None:
        code, row = details.code, details.row
        try:
            holdings_payload = self._latest_holdings(
                code,
                is_fund_of_funds=self._is_fund_of_funds(row),
            )
            details.errors.extend(holdings_payload.pop("_provider_errors"))
            row.update(holdings_payload)
            self._record_holdings(details, holdings_payload)
        except Exception as exc:  # noqa: BLE001 - One holding collection task cannot erase another fund.
            record_runtime_failure("fund.holdings", exc)
            row.update(self._empty_holdings(is_fund_of_funds=self._is_fund_of_funds(row)))
            details.gaps.append("fund_holdings_unavailable")
            details.errors.append(self._error(f"holdings:{code}", exc))

    @staticmethod
    def _record_holdings(details: _FundDetails, row: CurrentHoldings) -> None:
        code = details.code
        coverage = row["holdings_coverage"]
        if coverage["asset_allocation"] != "available":
            details.gaps.append("asset_allocation_missing")
        if coverage["direct_equity"] == "unavailable":
            details.gaps.append("direct_equity_holdings_missing")
        if coverage["bond"] == "unavailable":
            details.gaps.append("bond_holdings_missing")
        if coverage["target_fund"] == "unavailable":
            details.gaps.append("target_fund_holdings_unavailable")
        if coverage["lookthrough"] == "unavailable":
            details.gaps.append("target_fund_lookthrough_unavailable")
        if row["top_holdings"]:
            details.refs.append(
                {
                    "type": "fund_direct_equity_holdings",
                    "provider": "eastmoney",
                    "id": f"eastmoney.fund_archives:{code}:{row.get('holdings_period') or 'latest'}",
                }
            )
        if row["asset_allocation"]:
            details.refs.append(
                {
                    "type": "fund_asset_allocation",
                    "provider": "danjuan_public_http",
                    "id": f"danjuan.fund_asset_percent:{code}:{row.get('asset_allocation_period') or 'latest'}",
                }
            )
        if row["bond_holdings"]:
            details.refs.append(
                {
                    "type": "fund_bond_holdings",
                    "provider": "danjuan_public_http",
                    "id": f"danjuan.fund_asset_percent:{code}:{row.get('asset_allocation_period') or 'latest'}",
                }
            )
        if row["target_fund_holdings"] and row["target_fund_source_ref"]:
            details.refs.append(
                {
                    "type": "fund_target_disclosure",
                    "provider": "eastmoney_official_report",
                    "id": str(row["target_fund_source_ref"]),
                    "published_at": row["target_fund_published_at"],
                }
            )
        if row["lookthrough_holdings"]:
            target_code = row["target_fund_holdings"][0]["code"]
            details.refs.append(
                {
                    "type": "fund_target_etf_holdings",
                    "provider": "eastmoney",
                    "id": f"eastmoney.fund_archives:{target_code}:{row.get('lookthrough_period') or 'latest'}",
                }
            )

    def _include_benchmark(self, details: _FundDetails) -> None:
        code, row = details.code, details.row
        try:
            overview = self._normalize_overview(self.overview_loader(code))
            row["fund_overview"] = overview
            row["benchmark_definition"] = overview.get("benchmark_definition")
            if not overview:
                details.gaps.append("fund_overview_missing")
            else:
                details.refs.append(
                    {
                        "type": "fund_overview",
                        "provider": "danjuan_via_akshare",
                        "id": f"akshare.fund_individual_basic_info_xq:{code}",
                    }
                )
            if not row["benchmark_definition"]:
                details.gaps.append("benchmark_definition_missing")
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.overview", exc)
            row.update({"fund_overview": {}, "benchmark_definition": None})
            details.gaps.extend(["fund_overview_unavailable", "benchmark_definition_missing"])
            details.errors.append(self._error(f"overview:{code}", exc))
        try:
            performance = self._normalize_achievement(self.achievement_loader(code))
            row["benchmark_performance"] = performance
            if not performance:
                details.gaps.append("benchmark_performance_missing")
            else:
                details.refs.append(
                    {
                        "type": "fund_benchmark_performance",
                        "provider": "danjuan_public_http",
                        "id": f"danjuan.fund_achievement:{code}",
                    }
                )
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.benchmark", exc)
            row["benchmark_performance"] = []
            details.gaps.append("benchmark_performance_unavailable")
            details.errors.append(self._error(f"benchmark:{code}", exc))

    def _include_tenure_and_scale(self, details: _FundDetails) -> None:
        code, row = details.code, details.row
        try:
            manager_tenures = self._normalize_manager_tenures(self.manager_tenure_loader(code))
            row["manager_tenures"] = manager_tenures
            if not manager_tenures:
                details.gaps.append("manager_tenure_history_missing")
            else:
                details.refs.append(
                    {
                        "type": "fund_manager_tenure",
                        "provider": "eastmoney",
                        "id": f"eastmoney.fund_manager_tenure:{code}",
                    }
                )
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.tenure", exc)
            row["manager_tenures"] = []
            details.gaps.append("manager_tenure_history_unavailable")
            details.errors.append(self._error(f"manager_tenure:{code}", exc))
        try:
            scale_history = self._normalize_scale_history(self.scale_history_loader(code))
            row["scale_history"] = scale_history
            row["scale_change"] = self._scale_change(scale_history)
            if not scale_history:
                details.gaps.append("fund_scale_history_missing")
            else:
                details.refs.append(
                    {
                        "type": "fund_scale_history",
                        "provider": "eastmoney",
                        "id": f"eastmoney.fund_scale_history:{code}",
                    }
                )
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.scale", exc)
            row.update({"scale_history": [], "scale_change": {}})
            details.gaps.append("fund_scale_history_unavailable")
            details.errors.append(self._error(f"scale_history:{code}", exc))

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
            raise ValueError("investment_cycle is required; choose short_term, mid_term or long_term")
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

        provider_errors: list[dict[str, object]] = []
        candidate = self._historical_identity(code, provider_errors)
        is_fund_of_funds = self._is_fund_of_funds(candidate)
        holdings = self._historical_holdings(
            code,
            as_of_date=target_date,
            is_fund_of_funds=is_fund_of_funds,
            cancellation=cancellation,
        )
        provider_errors.extend(holdings.pop("_provider_errors"))
        source_refs = holdings.pop("_source_refs")
        candidate.update(holdings)
        row_gaps = self._historical_gaps(holdings, is_fund_of_funds, bool(source_refs))
        candidate["data_gap"] = list(row_gaps)
        candidate["quality_status"] = "degraded" if row_gaps else "available"

        retryable_gap = bool(row_gaps) and any(error.get("retryable") is True for error in provider_errors)
        return {
            "query": query or f"重建基金 {code} 在 {target_date.isoformat()} 可见的前十大持仓",
            "analysis_mode": "single_fund",
            "fund_codes": [code],
            "fund_category": candidate["fund_type"],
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

    def _historical_identity(
        self, code: str, provider_errors: list[dict[str, object]]
    ) -> dict[str, object]:
        identity: dict[str, object] = {}
        try:
            identity = next(
                (dict(row) for row in self.fund_master.rows() if str(row.get("fund_code") or "") == code),
                {},
            )
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.historical_catalog", exc)
            provider_errors.append(self._historical_error(f"fund_catalog:{code}", exc, retryable=True))

        return {
            "fund_code": code,
            "fund_name": str(identity.get("fund_name") or code),
            "fund_type": identity.get("fund_type"),
        }

    @staticmethod
    def _historical_gaps(
        holdings: HistoricalHoldings, is_fund_of_funds: bool, has_sources: bool
    ) -> list[str]:
        required_rows = holdings["lookthrough_holdings"] if is_fund_of_funds else holdings["top_holdings"]
        row_gaps: list[str] = []
        if len(required_rows) < 10:
            row_gaps.append("historical_top10_holdings_unavailable")
        if is_fund_of_funds and not holdings["target_fund_holdings"]:
            row_gaps.append("historical_target_fund_disclosure_unavailable")
        if not has_sources:
            row_gaps.append("historical_publication_proof_unavailable")
        return row_gaps

    @staticmethod
    def _report_text(pdf_bytes: bytes) -> str:
        reader = PdfReader(BytesIO(pdf_bytes), strict=False)
        return "\n".join(page.extract_text() or "" for page in reader.pages)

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
            if str(row.get("报告ID") or "").strip() and "报告" in str(row.get("公告标题") or "")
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
