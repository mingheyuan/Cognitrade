"""Date-bounded CNINFO membership, valuation and Eastmoney composition."""

from __future__ import annotations

import re
from collections.abc import Hashable, Mapping
from copy import deepcopy
from datetime import date, timedelta
from typing import TYPE_CHECKING, TypedDict, cast

import akshare as ak

from research_system.adapters.akshare.industry import (
    Classification,
    IndustryMetrics,
    business_breakdown,
    chain_roles,
    classification_evidence,
    industry_cycle,
    industry_growth,
    segment_concentration,
    select_classifications,
)
from research_system.adapters.akshare.mapping import (
    coerce_numeric,
    normalize_row,
)
from research_system.adapters.akshare.queries import (
    call_with_retry,
    record_table_failure,
    table_error_type,
)
from research_system.common.symbols import exchange_suffix, parse_six_digit_code
from research_system.contracts.providers import ProviderError

if TYPE_CHECKING:
    from pandas import DataFrame


class Publication(TypedDict):
    title: str
    url: object
    provider: str
    published_at: str
    date: str
    report_date: str


class IndustryContext(TypedDict, total=False):
    industry: object
    _source_trace: list[dict[str, object]] | None


class FixedProfile(TypedDict):
    data: Mapping[str, object]
    _pit_context: Mapping[str, object]


_REPORT_TITLE = re.compile(r"(?P<year>20\d{2})\s*年\s*(?P<half>半)?年度报告")
_HTML_TAG = re.compile(r"<[^>]+>")


def _fetch_industry_table(snapshot_date: date) -> DataFrame:
    return call_with_retry(
        lambda: ak.stock_industry_pe_ratio_cninfo(
            symbol="证监会行业分类", date=snapshot_date.strftime("%Y%m%d")
        ),
        retries=1,
        delay_seconds=0.2,
    )


class AkSharePitContextAdapter:
    """Reconstruct dimensions 5 and 7 from date-bounded structured sources.

    Native UZI's live fetchers use today's company profile and the newest
    business-composition row.  This adapter deliberately uses CNINFO's dated
    industry-change archive, CNINFO's dated industry aggregates, and only a
    business-composition period whose report was visible by ``as_of_date``.
    """

    vendor_name = "akshare_cninfo_pit"

    def get_industry_snapshot(
        self,
        *,
        symbol: str,
        as_of_date: date,
    ) -> dict[str, object]:
        history, classification_trace = self._classification_history(
            symbol=symbol,
            as_of_date=as_of_date,
        )
        selected = select_classifications(history)
        if not selected:
            return {
                "industry": None,
                "classification": {},
                "availability": "data_gap",
                "data_gap": ["historical_industry_classification_unavailable"],
                "degrade_reason": "historical_industry_classification_unavailable",
                "_source": self._source("cninfo.industry_change"),
                "_source_trace": classification_trace,
            }

        primary = selected[0].copy()
        csrc = next(
            (row for row in selected if "证监会" in str(row["classification_standard"])), primary
        )
        valuation_name = str(csrc["industry_name"] or "").strip()
        current, previous, trace = self._valuation_history(valuation_name, as_of_date)
        growth = industry_growth(current=current, previous=previous)
        cycle = industry_cycle(growth)
        industry = str(primary["industry_name"] or "").strip()
        classification = {
            "name": industry,
            "standard": primary["classification_standard"],
            "code": primary["industry_code"],
            "effective_date": primary["effective_date"],
            "as_of_date": as_of_date.isoformat(),
            "primary": primary,
            "standards": selected,
            "history_count": len(history),
        }
        return {
            "industry": industry,
            "classification": classification,
            "classification_version": (
                f"{primary['classification_standard']}@{primary['effective_date']}"
            ),
            "valuation": current,
            "cninfo_metrics": self._native_cninfo_metrics(current, as_of_date=as_of_date),
            "industry_pe": current.get("pe_weighted"),
            # This is listed-company aggregate profit growth, not the native
            # industry's market growth estimate. Keep it as separate evidence.
            "industry_profit_growth": growth,
            "cycle": cycle,
            "historical_evidence": classification_evidence(primary, current),
            "availability": "available",
            "data_gap": [
                name
                for name, value in (
                    ("industry_valuation_missing", current),
                    ("industry_profit_growth_missing", growth),
                    ("industry_cycle_missing", cycle),
                )
                if not value
            ],
            "_source": self._source("cninfo.industry_change"),
            "_source_trace": [
                *classification_trace,
                *trace,
            ],
        }

    def _valuation_history(
        self, name: str, as_of_date: date
    ) -> tuple[IndustryMetrics, IndustryMetrics, list[dict[str, object]]]:
        current, current_trace = self._industry_metrics(
            industry_name=name,
            as_of_date=as_of_date,
            source_id="cninfo.industry_pe.current",
        )
        comparison_date = as_of_date - timedelta(days=365)
        previous, previous_trace = self._industry_metrics(
            industry_name=name,
            as_of_date=comparison_date,
            source_id="cninfo.industry_pe.comparison",
        )
        return current, previous, [*current_trace, *previous_trace]

    @classmethod
    def _native_cninfo_metrics(
        cls, metrics: Mapping[str, object], *, as_of_date: date
    ) -> dict[str, object]:
        """Expose the native field names for this same dated CSRC/CNInfo row.

        The host's industry_pe can later prefer a Shenwan valuation. Only
        this endpoint result is valid evidence for native cninfo_metrics.
        """
        data_date = cls._calendar_date(metrics.get("data_date"))
        if data_date is None or data_date > as_of_date or not metrics.get("industry_name"):
            return {}
        count = coerce_numeric(metrics.get("company_count"))
        return {
            "industry_name_match": metrics["industry_name"],
            "company_count": int(count) if count is not None else None,
            "total_mcap_yi": metrics.get("market_cap_yi"),
            "net_profit_yi": metrics.get("net_profit_yi"),
            "industry_pe_weighted": metrics.get("pe_weighted"),
            "industry_pe_median": metrics.get("pe_median"),
            "data_date": data_date.strftime("%Y%m%d"),
        }

    def get_company_cninfo_metrics(
        self,
        *,
        symbol: str,
        as_of_date: date,
    ) -> dict[str, object]:
        """Resolve this issuer's dated CSRC membership before selecting aggregates.

        A missing CSRC record is a failed primary attempt, allowing the caller
        to use the pinned SW-to-CSRC mapping as an explicitly marked fallback.
        """
        code = parse_six_digit_code(symbol)
        history, trace = self._classification_history(symbol=symbol, as_of_date=as_of_date)
        history = [row for row in history if parse_six_digit_code(str(row["symbol"])) == code]
        selected = select_classifications(history)
        csrc = [row for row in selected if "证监会" in str(row["classification_standard"])]
        if not csrc:
            return {
                "metrics": {},
                "source_trace": trace
                + [
                    {
                        "source_id": "cninfo.company_csrc_classification",
                        "status": "no_data",
                        "reason": "company_csrc_classification_unavailable",
                        "symbol": code,
                        "as_of_date": as_of_date.isoformat(),
                    }
                ],
            }
        membership = max(csrc, key=lambda row: row["effective_date"])
        name = str(membership["industry_name"] or "").strip()
        current, metrics_trace = self._industry_metrics(
            industry_name=name, as_of_date=as_of_date, source_id="cninfo.industry_pe.current"
        )
        metrics = self._native_cninfo_metrics(current, as_of_date=as_of_date)
        source = {
            "provider": "cninfo.industry_pe",
            "origin": "direct",
            "hypothesis": False,
            "source_interface": "p_sysapi1087",
            "classification_source_interface": "p_stock2110",
            "classification_method": "issuer_csrc_membership",
            "symbol": code,
            "classification_standard": membership["classification_standard"],
            "classification_code": membership["industry_code"],
            "classification_effective_date": membership["effective_date"],
            "industry_name": name,
            "data_date": metrics.get("data_date"),
            "as_of_date": as_of_date.isoformat(),
        }
        return {
            "metrics": metrics,
            "classification": membership,
            "field_source": source,
            "source_trace": trace
            + [
                {
                    "source_id": "cninfo.company_csrc_classification",
                    "status": "available",
                    "industry_name": name,
                    "symbol": code,
                    "effective_date": membership["effective_date"],
                    "query_params": {
                        "scode": code,
                        "sdate": "1990-01-01",
                        "edate": as_of_date.isoformat(),
                    },
                }
            ]
            + metrics_trace,
        }

    def get_fixed_profile_industry_snapshot(
        self,
        *,
        symbol: str,
        as_of_date: date,
        fixed_profile: FixedProfile,
    ) -> dict[str, object]:
        """Query dated industry metrics for the caller's already-proved identity.

        This does not reclassify the company or promote issuer disclosure to a
        formal classification. Missing matching historical metrics stay gaps.
        """
        raw, proof = fixed_profile["data"], fixed_profile["_pit_context"]
        industry = str(raw.get("industry") or "").strip()
        current: IndustryMetrics = {}
        previous: IndustryMetrics = {}
        trace: list[dict[str, object]] = []
        if industry:
            current, previous, trace = self._valuation_history(industry, as_of_date)
        growth = industry_growth(current=current, previous=previous)
        cycle = industry_cycle(growth)
        basis = proof.get("industry_basis") or "bound_profile"
        gaps = [
            key
            for key, value in (
                ("historical_industry_identity_missing", industry),
                ("industry_valuation_missing", current),
                ("industry_profit_growth_missing", growth),
                ("industry_cycle_missing", cycle),
            )
            if not value
        ]
        return {
            "industry": industry or None,
            "classification": {
                "name": industry or None,
                "basis": basis,
                "standard": proof.get("classification_system") if basis == "classification" else None,
                "as_of_date": as_of_date.isoformat(),
            },
            "profile_input": deepcopy(proof),
            "valuation": current,
            "cninfo_metrics": self._native_cninfo_metrics(current, as_of_date=as_of_date),
            "industry_pe": current.get("pe_weighted"),
            "industry_profit_growth": growth,
            "cycle": cycle,
            "historical_evidence": [],
            "availability": "available" if not gaps else "degraded" if industry else "data_gap",
            "data_gap": gaps,
            "degrade_reason": gaps[0] if gaps else None,
            "_source": self._source("data_center.fixed_profile"),
            "_source_trace": [
                {
                    "source_id": "data_center.fixed_profile",
                    "status": "available" if industry else "no_data",
                    "snapshot_id": proof["snapshot_id"],
                    "snapshot_hash": proof["snapshot_hash"],
                    "query_scope": "bound_identity_not_new_observation",
                },
                *trace,
            ],
        }

    def get_chain_snapshot(
        self,
        *,
        symbol: str,
        as_of_date: date,
        industry_context: IndustryContext | None = None,
    ) -> dict[str, object]:
        code = parse_six_digit_code(symbol)
        prefixed = f"{exchange_suffix(code)}{code}"
        trace: list[dict[str, object]] = []
        try:
            frame = call_with_retry(
                lambda: ak.stock_zygc_em(symbol=prefixed),
                retries=1,
                delay_seconds=0.2,
            )
        except ProviderError as exc:
            record_table_failure("business_composition", exc)
            return {
                "availability": "data_gap",
                "data_gap": ["historical_business_composition_provider_failure"],
                "degrade_reason": "historical_business_composition_provider_failure",
                "_source": self._source("em_data.stock_zygc"),
                "_source_trace": [
                    {
                        "source_id": "em_data.stock_zygc",
                        "status": "provider_unavailable",
                        "error_type": table_error_type(exc),
                    }
                ],
            }
        rows = self._normalized_rows(frame)
        trace.append(
            {
                "source_id": "em_data.stock_zygc",
                "status": "available" if rows else "no_data",
                "count": len(rows),
            }
        )
        publications, publication_trace = self._report_publications(
            symbol=code,
            as_of_date=as_of_date,
        )
        trace.extend(publication_trace)
        periods: dict[date, list[dict[str, object]]] = {}
        for row in rows:
            report_day = self._calendar_date(row.get("报告日期"))
            if report_day is not None and report_day <= as_of_date:
                periods.setdefault(report_day, []).append(row)
        for period in sorted(periods, reverse=True):
            announcement = publications.get(period)
            if announcement is not None:
                published_at = date.fromisoformat(announcement["published_at"])
                basis = "cninfo_actual_publication"
            else:
                published_at = self._conservative_publication_date(period)
                basis = "statutory_conservative_deadline"
            if published_at <= as_of_date:
                return self._chain_result(
                    periods[period],
                    period,
                    published_at,
                    basis,
                    announcement,
                    industry_context,
                    as_of_date,
                    trace,
                )
        return {
            "availability": "data_gap",
            "data_gap": ["historical_business_composition_unavailable"],
            "degrade_reason": "historical_business_composition_unavailable",
            "_source": self._source("em_data.stock_zygc"),
            "_source_trace": trace,
        }

    def _chain_result(
        self,
        rows: list[dict[str, object]],
        selected_period: date,
        published_at: date,
        publication_basis: str,
        announcement: Publication | None,
        industry_context: IndustryContext | None,
        as_of_date: date,
        trace: list[dict[str, object]],
    ) -> dict[str, object]:
        selected_rows = [
            {
                **row,
                "report_date": selected_period.isoformat(),
                "published_at": published_at.isoformat(),
                "publication_basis": publication_basis,
            }
            for row in rows
        ]
        breakdown = business_breakdown(selected_rows)
        industry = ""
        if industry_context is not None:
            industry = str(industry_context.get("industry") or "").strip()
            prior = industry_context.get("_source_trace")
            if prior:
                trace = [*prior, *trace]
        upstream, downstream = chain_roles(
            industry=industry,
            as_of_date=as_of_date,
        )
        concentration = segment_concentration(
            breakdown,
            report_date=selected_period,
        )
        return {
            "industry": industry or None,
            "main_business_raw": selected_rows,
            "main_business_breakdown": breakdown,
            "upstream": upstream,
            "downstream": downstream,
            "concentration": concentration,
            "report_date": selected_period.isoformat(),
            "published_at": published_at.isoformat(),
            "publication_basis": publication_basis,
            "publication_evidence": [announcement] if announcement is not None else [],
            "availability": "available",
            "data_gap": [
                name
                for name, value in (
                    ("chain_upstream_taxonomy_missing", upstream),
                    ("chain_downstream_taxonomy_missing", downstream),
                    ("business_segment_concentration_missing", concentration),
                )
                if not value
            ],
            "_source": self._source("em_data.stock_zygc"),
            "_source_trace": trace,
        }

    def _classification_history(
        self,
        *,
        symbol: str,
        as_of_date: date,
    ) -> tuple[list[Classification], list[dict[str, object]]]:
        code = parse_six_digit_code(symbol)
        try:
            frame = call_with_retry(
                lambda: ak.stock_industry_change_cninfo(
                    symbol=code,
                    start_date="19900101",
                    end_date=as_of_date.strftime("%Y%m%d"),
                ),
                retries=1,
                delay_seconds=0.2,
            )
        except ProviderError as exc:
            record_table_failure("classification_history", exc)
            return [], [
                {
                    "source_id": "cninfo.industry_change",
                    "status": "provider_unavailable",
                    "error_type": table_error_type(exc),
                }
            ]
        rows: list[Classification] = []
        for raw in self._normalized_rows(frame):
            effective = self._calendar_date(raw.get("变更日期"))
            if effective is None or effective > as_of_date:
                continue
            rows.append(
                {
                    "security_name": raw.get("新证券简称") or raw.get("机构名称"),
                    "symbol": raw.get("证券代码") or code,
                    "classification_standard": raw.get("分类标准"),
                    "classification_standard_code": raw.get("分类标准编码"),
                    "industry_code": raw.get("行业编码"),
                    "industry_section": raw.get("行业门类"),
                    "industry_large": raw.get("行业大类"),
                    "industry_middle": raw.get("行业中类"),
                    "industry_small": raw.get("行业次类"),
                    "industry_name": raw.get("行业大类") or raw.get("行业中类") or raw.get("行业门类"),
                    "effective_date": effective.isoformat(),
                }
            )
        rows.sort(key=lambda row: row["effective_date"])
        return rows, [
            {
                "source_id": "cninfo.industry_change",
                "status": "available" if rows else "no_data",
                "count": len(rows),
            }
        ]

    def _industry_metrics(
        self,
        *,
        industry_name: str,
        as_of_date: date,
        source_id: str,
    ) -> tuple[IndustryMetrics, list[dict[str, object]]]:
        if not industry_name:
            return {}, [{"source_id": source_id, "status": "no_data", "count": 0}]
        last_error: str | None = None
        for offset in range(10):
            snapshot_date = as_of_date - timedelta(days=offset)
            try:
                frame = _fetch_industry_table(snapshot_date)
            except ProviderError as exc:
                record_table_failure("industry_metrics", exc)
                last_error = table_error_type(exc)
                continue
            # The optional SDK response may omit the valuation table or its headers.
            if frame is None or getattr(frame, "empty", True):
                continue
            row = self._match_industry_metrics(frame, industry_name)
            if row is None:
                continue
            normalized = normalize_row(row)
            metrics: IndustryMetrics = {
                "industry_name": normalized.get("行业名称") or industry_name,
                "industry_code": normalized.get("行业编码"),
                "industry_level": normalized.get("行业层级"),
                "data_date": (
                    self._calendar_date(normalized.get("变动日期")) or snapshot_date
                ).isoformat(),
                "company_count": coerce_numeric(normalized.get("公司数量")),
                "included_company_count": coerce_numeric(normalized.get("纳入计算公司数量")),
                "market_cap_yi": coerce_numeric(normalized.get("总市值-静态")),
                "net_profit_yi": coerce_numeric(normalized.get("净利润-静态")),
                "pe_weighted": coerce_numeric(normalized.get("静态市盈率-加权平均")),
                "pe_median": coerce_numeric(normalized.get("静态市盈率-中位数")),
                "pe_average": coerce_numeric(normalized.get("静态市盈率-算术平均")),
            }
            return metrics, [
                {
                    "source_id": source_id,
                    "status": "available",
                    "count": 1,
                    "data_date": metrics["data_date"],
                }
            ]
        trace: dict[str, object] = {"source_id": source_id, "status": "no_data", "count": 0}
        if last_error is not None:
            trace.update(
                status="provider_unavailable",
                error_type=last_error,
            )
        return {}, [trace]

    @staticmethod
    def _match_industry_metrics(
        frame: DataFrame, industry_name: str
    ) -> Mapping[Hashable, object] | None:
        # Not every CNINFO response supplies the classification column.
        if "行业名称" not in getattr(frame, "columns", []):
            return None
        names = frame["行业名称"].astype(str)
        exact = frame[names == industry_name]
        if not exact.empty:
            return exact.iloc[0].to_dict()
        compact = re.sub(r"[、，,\s]", "", industry_name)
        for index, name in names.items():
            candidate = re.sub(r"[、，,\s]", "", str(name))
            if compact and (compact in candidate or candidate in compact):
                # CNINFO supplies a table with its original numeric row index.
                return frame.loc[cast(int, index)].to_dict()
        return None

    def _report_publications(
        self,
        *,
        symbol: str,
        as_of_date: date,
    ) -> tuple[dict[date, Publication], list[dict[str, object]]]:
        start = as_of_date - timedelta(days=800)
        try:
            frame = call_with_retry(
                lambda: ak.stock_zh_a_disclosure_report_cninfo(
                    symbol=symbol,
                    market="沪深京",
                    keyword="年度报告",
                    category="",
                    start_date=start.strftime("%Y%m%d"),
                    end_date=as_of_date.strftime("%Y%m%d"),
                ),
                retries=1,
                delay_seconds=0.2,
            )
        except ProviderError as exc:
            record_table_failure("report_publications", exc)
            return {}, [
                {
                    "source_id": "cninfo.disclosure_report",
                    "status": "provider_unavailable",
                    "error_type": table_error_type(exc),
                }
            ]
        publications: dict[date, Publication] = {}
        for row in self._normalized_rows(frame):
            title = _HTML_TAG.sub("", str(row.get("公告标题") or ""))
            if "摘要" in title or "取消" in title:
                continue
            match = _REPORT_TITLE.search(title)
            published = self._calendar_date(row.get("公告时间"))
            if match is None or published is None or published > as_of_date:
                continue
            year = int(match.group("year"))
            report_date = date(year, 6, 30) if match.group("half") else date(year, 12, 31)
            candidate: Publication = {
                "title": title,
                "url": row.get("公告链接"),
                "provider": "cninfo.disclosure_report",
                "published_at": published.isoformat(),
                "date": published.isoformat(),
                "report_date": report_date.isoformat(),
            }
            previous = publications.get(report_date)
            if previous is None or previous["published_at"] > published.isoformat():
                publications[report_date] = candidate
        return publications, [
            {
                "source_id": "cninfo.disclosure_report",
                "status": "available" if publications else "no_data",
                "count": len(publications),
            }
        ]

    @staticmethod
    def _conservative_publication_date(report_date: date) -> date:
        if (report_date.month, report_date.day) == (12, 31):
            return date(report_date.year + 1, 4, 30)
        if (report_date.month, report_date.day) == (6, 30):
            return date(report_date.year, 8, 31)
        if (report_date.month, report_date.day) == (3, 31):
            return date(report_date.year, 4, 30)
        if (report_date.month, report_date.day) == (9, 30):
            return date(report_date.year, 10, 31)
        return report_date + timedelta(days=120)

    @staticmethod
    def _normalized_rows(frame: DataFrame | None) -> list[dict[str, object]]:
        # AKShare can return non-tabular placeholders when no records exist.
        if frame is None or getattr(frame, "empty", True):
            return []
        return [normalize_row(row) for row in frame.to_dict("records")]

    @staticmethod
    def _calendar_date(value: object) -> date | None:
        if isinstance(value, date):
            return value
        text = str(value or "").strip().replace("/", "-")
        for candidate in (text, text[:10]):
            try:
                day = date.fromisoformat(candidate)
            except ValueError:
                # CNINFO sends a mixture of ISO days, timestamps and compact date prefixes.
                day = None
            else:
                return day
        compact = re.match(r"^(20\d{2})(\d{2})(\d{2})", text)
        if compact:
            try:
                day = date(*(int(part) for part in compact.groups()))
            except ValueError:
                # An invalid calendar day cannot establish publication.
                day = None
        return day

    @staticmethod
    def _source(source_id: str) -> dict[str, object]:
        return {
            "vendor": "akshare_cninfo_pit",
            "provider_id": "akshare_cninfo_pit",
            "source_id": source_id,
        }


__all__ = ["AkSharePitContextAdapter"]
