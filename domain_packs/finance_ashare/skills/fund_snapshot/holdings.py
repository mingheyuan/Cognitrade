"""Select current disclosures or reconstruct just the published historical holdings."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import NotRequired, Protocol, TypedDict

from pypdf.errors import PyPdfError

from domain_packs.finance_ashare.skills.fund_snapshot.disclosures import (
    FundDisclosures,
    PeriodicReport,
)
from domain_packs.finance_ashare.skills.fund_snapshot.fields import (
    SecurityHolding,
    TargetFund,
)
from research_system.common.records import parse_values
from research_system.runtime.event_store import record_runtime_failure

# Keep transport, decoding and column errors specific to each fund and source.
FUND_SOURCE_ERRORS = (OSError, ValueError, TypeError, LookupError, RuntimeError, ArithmeticError)


class _Cancellation(Protocol):
    def is_set(self) -> bool: ...


class _Coverage(TypedDict):
    asset_allocation: str
    direct_equity: str
    bond: str
    target_fund: str
    lookthrough: str
    is_fund_of_funds: bool


class _Holdings(TypedDict):
    top_holdings: list[SecurityHolding]
    holdings_period: str | None
    top10_concentration_pct: float | None
    holdings_source: str
    asset_allocation: list[dict[str, object]]
    asset_allocation_period: str | None
    bond_holdings: list[SecurityHolding]
    target_fund_holdings: list[TargetFund]
    target_fund_period: str | None
    target_fund_source_ref: str | None
    target_fund_published_at: str | None
    lookthrough_holdings: list[dict[str, object]]
    lookthrough_period: str | None
    holdings_coverage: _Coverage


class CurrentHoldings(_Holdings):
    _provider_errors: NotRequired[list[dict[str, str]]]


class HistoricalHoldings(_Holdings):
    holdings_published_at: str | None
    lookthrough_published_at: str | None
    _source_refs: NotRequired[list[dict[str, object]]]
    _provider_errors: NotRequired[list[dict[str, object]]]


@dataclass
class _TargetExposure:
    target: TargetFund = field(default_factory=TargetFund)
    stocks: list[dict[str, object]] = field(default_factory=list)
    period: str | None = None
    published_at: str | None = None

    def set_positions(self, rows: list[SecurityHolding], period: str | None) -> None:
        # Retain the disclosed target even if its own equity request failed.
        self.stocks = [
            {
                **row,
                "security_type": "equity",
                "effective_weight_pct": round(float(fund_weight) * float(stock_weight) / 100.0, 6)
                if (fund_weight := self.target.get("weight_pct")) is not None
                and (stock_weight := row["weight_pct"]) is not None
                else None,
            }
            for row in rows[:20]
        ]
        self.period = period


def _concentration(rows: list[SecurityHolding]) -> float | None:
    weights = [weight for row in rows[:10] if (weight := row["weight_pct"]) is not None]
    return round(sum(weights), 4) if weights else None


def _asset_coverage(rows: list[SecurityHolding], weight: float | None) -> str:
    if rows:
        return "available"
    return "not_applicable" if weight == 0 else "unavailable"


def _coverage(relevant: bool, available: bool) -> str:
    if not relevant:
        return "not_applicable"
    return "available" if available else "unavailable"


_REPORT_PARSE_ERRORS = (PyPdfError, ValueError, TypeError, LookupError, OSError, ArithmeticError)


def _disclosure_proof(report: PeriodicReport, source_type: str, content_hash: str) -> dict[str, object]:
    return {
        "type": source_type,
        "provider": "eastmoney_official_report",
        "id": report["content_ref"],
        "content_ref": report["content_ref"],
        "content_hash": content_hash,
        "immutable_proof": True,
        "published_at": report["published_at"],
        "period_end": report["period_end"].isoformat(),
        "report_id": report["report_id"],
    }


class FundHoldings(FundDisclosures, ABC):
    holdings_loader: Callable[[str, str], object]
    asset_holdings_loader: Callable[[str, str], object]
    target_fund_loader: Callable[[str], object]
    report_pdf_loader: Callable[[str], bytes]

    @staticmethod
    @abstractmethod
    def _report_text(pdf_bytes: bytes) -> str: ...

    def _latest_holdings(
        self,
        code: str,
        *,
        is_fund_of_funds: bool,
    ) -> CurrentHoldings:
        direct_equities, direct_period, provider_errors = self._latest_direct_equity_holdings(code)

        allocation, asset_stocks, bonds, asset_period = self._latest_assets(
            code, direct_period, provider_errors
        )
        if not direct_equities and asset_stocks:
            # Keep a bounded disclosure superset so the strict parent adapter
            # can skip unsupported/duplicate rows and still select ten A-shares.
            direct_equities = asset_stocks[:20]
            direct_period = asset_period
        allocation_weights = {
            str(row["asset_type"]): self._numeric(row["weight_pct"]) for row in allocation
        }
        position = _TargetExposure()
        if is_fund_of_funds:
            allocation = self._latest_target(code, position, allocation, provider_errors)
        return {
            "top_holdings": direct_equities,
            "holdings_period": direct_period or asset_period,
            "top10_concentration_pct": _concentration(direct_equities),
            "holdings_source": "eastmoney_and_danjuan_public_disclosures",
            "asset_allocation": allocation,
            "asset_allocation_period": asset_period,
            "bond_holdings": bonds,
            "target_fund_holdings": [position.target] if position.target else [],
            "target_fund_period": position.target.get("report_date"),
            "target_fund_source_ref": position.target.get("source_ref"),
            "target_fund_published_at": position.target.get("published_at"),
            "lookthrough_holdings": position.stocks,
            "lookthrough_period": position.period,
            "holdings_coverage": {
                "asset_allocation": "available" if allocation else "unavailable",
                "direct_equity": _asset_coverage(direct_equities, allocation_weights.get("stock")),
                "bond": _asset_coverage(bonds, allocation_weights.get("bond")),
                "target_fund": _coverage(is_fund_of_funds, bool(position.target)),
                "lookthrough": _coverage(is_fund_of_funds, bool(position.stocks)),
                "is_fund_of_funds": is_fund_of_funds,
            },
            "_provider_errors": provider_errors,
        }

    def _latest_assets(
        self, code: str, direct_period: str | None, provider_errors: list[dict[str, str]]
    ) -> tuple[list[dict[str, object]], list[SecurityHolding], list[SecurityHolding], str | None]:
        asset_allocation: list[dict[str, object]] = []
        asset_period: str | None = None
        asset_stocks: list[SecurityHolding] = []
        bond_holdings: list[SecurityHolding] = []
        for report_date in self._asset_report_dates(direct_period):
            try:
                asset_allocation, asset_stocks, bond_holdings, asset_period = (
                    self._normalize_asset_holdings(self.asset_holdings_loader(code, report_date))
                )
                if asset_allocation:
                    break
            except FUND_SOURCE_ERRORS as exc:
                record_runtime_failure("fund.asset_holdings", exc)
                provider_errors.append(self._error(f"asset_holdings:{code}:{report_date}", exc))
        return asset_allocation, asset_stocks, bond_holdings, asset_period

    def _latest_target(
        self,
        code: str,
        position: _TargetExposure,
        allocation: list[dict[str, object]],
        provider_errors: list[dict[str, str]],
    ) -> list[dict[str, object]]:
        try:
            target = self._normalize_target_fund(self.target_fund_loader(code))
            if target:
                position.target = target
                rows, period, errors = self._latest_direct_equity_holdings(target["code"])
                provider_errors.extend(errors)
                position.set_positions(rows, period)
                allocation = self._split_target_fund_allocation(allocation, target)
        except Exception as exc:  # noqa: BLE001 - One target fund has its own disclosure and source references.
            record_runtime_failure("fund.target_disclosure", exc)
            provider_errors.append(self._error(f"target_fund_disclosure:{code}", exc))
        return allocation

    def _historical_holdings(
        self,
        code: str,
        *,
        as_of_date: date,
        is_fund_of_funds: bool,
        cancellation: _Cancellation | None,
    ) -> HistoricalHoldings:
        provider_errors: list[dict[str, object]] = []
        source_refs: list[dict[str, object]] = []
        direct_equities: list[SecurityHolding] = []
        direct_period: str | None = None
        holdings_published_at: str | None = None
        position = _TargetExposure()
        if is_fund_of_funds:
            position = self._historical_exposure(
                code, as_of_date, cancellation, source_refs, provider_errors
            )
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
                holdings_published_at = str(direct_ref["published_at"])
        return {
            "top_holdings": direct_equities,
            "holdings_period": direct_period,
            "holdings_published_at": holdings_published_at,
            "top10_concentration_pct": _concentration(direct_equities),
            "holdings_source": "eastmoney_official_periodic_reports",
            "asset_allocation": [],
            "asset_allocation_period": None,
            "bond_holdings": [],
            "target_fund_holdings": [position.target] if position.target else [],
            "target_fund_period": position.target.get("report_date"),
            "target_fund_source_ref": position.target.get("source_ref"),
            "target_fund_published_at": position.target.get("published_at"),
            "lookthrough_holdings": position.stocks,
            "lookthrough_period": position.period,
            "lookthrough_published_at": position.published_at,
            "holdings_coverage": {
                "asset_allocation": "not_requested",
                "direct_equity": _coverage(not is_fund_of_funds, bool(direct_equities)),
                "bond": "not_requested",
                "target_fund": _coverage(is_fund_of_funds, bool(position.target)),
                "lookthrough": _coverage(is_fund_of_funds, bool(position.stocks)),
                "is_fund_of_funds": is_fund_of_funds,
            },
            "_source_refs": source_refs,
            "_provider_errors": provider_errors,
        }

    def _historical_exposure(
        self,
        code: str,
        as_of_date: date,
        cancellation: _Cancellation | None,
        source_refs: list[dict[str, object]],
        provider_errors: list[dict[str, object]],
    ) -> _TargetExposure:
        target, parent_ref, parent_errors = self._historical_target_fund(
            code,
            as_of_date=as_of_date,
            cancellation=cancellation,
        )
        provider_errors.extend(parent_errors)
        position = _TargetExposure(target)
        if not target:
            return position
        if parent_ref:
            source_refs.append(parent_ref)
        target_code = target["code"]
        rows, period, target_ref, target_errors = self._historical_direct_equity_holdings(
            target_code,
            as_of_date=as_of_date,
            source_type="fund_target_etf_holdings",
            cancellation=cancellation,
        )
        provider_errors.extend(target_errors)
        if target_ref:
            source_refs.append(target_ref)
            position.published_at = str(target_ref["published_at"])
        position.set_positions(rows, period)
        return position

    def _latest_historical_report(
        self, code: str, as_of_date: date, errors: list[dict[str, object]], *, target: bool
    ) -> PeriodicReport | None:
        try:
            reports = self._periodic_report_refs(code, as_of_date=as_of_date)
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.target_reports" if target else "fund.holding_reports", exc)
            errors.append(self._historical_error(f"fund_reports:{code}", exc, retryable=True))
            return None
        if reports:
            # A failure for the latest report must not select an older disclosure.
            return reports[0]
        stage = "historical_target_fund_proof" if target else "historical_publication_proof"
        errors.append(
            {
                "stage": f"{stage}:{code}",
                "error_type": "MatchingOfficialReportUnavailable",
                "retryable": False,
            }
        )
        return None

    def _read_official_pdf(
        self, source_ref: str, code: str, report_id: str, errors: list[dict[str, object]], *, target: bool
    ) -> bytes | None:
        try:
            pdf_bytes = self.report_pdf_loader(source_ref)
            if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b"%PDF"):
                raise ValueError("official periodic report is not a PDF")
        except Exception as exc:  # noqa: BLE001 - HTTP and browser failures are isolated to the requested official report.
            record_runtime_failure("fund.target_pdf" if target else "fund.report_pdf", exc)
            stage = "target_fund_report_pdf" if target else "fund_report_pdf"
            errors.append(self._historical_error(f"{stage}:{code}:{report_id}", exc, retryable=True))
            return None
        else:
            return pdf_bytes

    def _historical_direct_equity_holdings(
        self,
        code: str,
        *,
        as_of_date: date,
        source_type: str,
        cancellation: _Cancellation | None,
    ) -> tuple[
        list[SecurityHolding],
        str | None,
        dict[str, object] | None,
        list[dict[str, object]],
    ]:
        errors: list[dict[str, object]] = []
        report = self._latest_historical_report(code, as_of_date, errors, target=False)
        if report is None:
            return [], None, None, errors
        period_end = report["period_end"]
        if cancellation is not None and cancellation.is_set():
            raise RuntimeError("fund holdings reconstruction cancelled")
        holding_period = self._load_matching_period(code, period_end, errors)
        if holding_period is None:
            return [], None, None, errors
        source_ref = report["content_ref"]
        pdf_bytes = self._read_official_pdf(source_ref, code, report["report_id"], errors, target=False)
        if pdf_bytes is None:
            return [], None, None, errors
        try:
            self._verify_holdings_against_report(
                holding_period[1][:20],
                pdf_bytes=pdf_bytes,
                period_end=period_end,
                fund_code=code,
            )
        except (
            _REPORT_PARSE_ERRORS
        ) as exc:  # A malformed report cannot verify the selected period or holdings.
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
        proof = _disclosure_proof(report, source_type, hashlib.sha256(pdf_bytes).hexdigest())
        return rows[:20], label, proof, errors

    def _load_matching_period(
        self, code: str, period_end: date, errors: list[dict[str, object]]
    ) -> tuple[str, list[SecurityHolding]] | None:
        try:
            payload = self.holdings_loader(code, str(period_end.year))
            periods = self._normalize_holding_periods(payload)
        except FUND_SOURCE_ERRORS as exc:
            record_runtime_failure("fund.holding_periods", exc)
            errors.append(
                self._historical_error(
                    f"direct_equity_holdings:{code}:{period_end.year}",
                    exc,
                    retryable=True,
                )
            )
            return None
        holding_period = next(
            ((label, rows) for candidate_end, label, rows in periods if candidate_end == period_end),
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
        return holding_period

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

    def _historical_target_fund(
        self,
        code: str,
        *,
        as_of_date: date,
        cancellation: _Cancellation | None,
    ) -> tuple[TargetFund, dict[str, object] | None, list[dict[str, object]]]:
        errors: list[dict[str, object]] = []
        report = self._latest_historical_report(code, as_of_date, errors, target=True)
        if report is None:
            return {}, None, errors
        if cancellation is not None and cancellation.is_set():
            raise RuntimeError("fund holdings reconstruction cancelled")
        source_ref = report["content_ref"]
        pdf_bytes = self._read_official_pdf(source_ref, code, report["report_id"], errors, target=True)
        if pdf_bytes is None:
            return {}, None, errors
        try:
            text = self._report_text(pdf_bytes)
            self._verify_report_fund_code(text, code)
            target = self._parse_target_fund_report(
                text,
                report_id=report["report_id"],
                source_ref=source_ref,
            )
        except (
            _REPORT_PARSE_ERRORS
        ) as exc:  # Malformed PDF or target identity invalidates this disclosure only.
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
        if target_period != report["period_end"]:
            errors.append(
                {
                    "stage": f"target_fund_report_content:{code}:{report['report_id']}",
                    "error_type": "TargetFundDisclosureUnsupported",
                    "retryable": False,
                }
            )
            return {}, None, errors
        digest = hashlib.sha256(pdf_bytes).hexdigest()
        target.update({"published_at": report["published_at"], "content_hash": digest})
        proof = _disclosure_proof(report, "fund_target_disclosure", digest)
        return self._normalize_target_fund(target), proof, errors

    @classmethod
    def _normalize_holding_periods(
        cls,
        payload: object,
    ) -> list[tuple[date, str, list[SecurityHolding]]]:
        groups: list[tuple[str, list[dict[str, object]]]] = []
        if (
            isinstance(payload, list)
            and payload
            and all(isinstance(item, dict) and "rows" in item for item in payload)
        ):
            groups = [
                (
                    str(item.get("period") or "").strip(),
                    [dict(row) for row in parse_values(item.get("rows")) if isinstance(row, dict)],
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
            normalized, _period = cls._normalize_holdings([{"period": label, "rows": raw_rows}])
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
            except FUND_SOURCE_ERRORS as exc:
                record_runtime_failure("fund.equity_holdings", exc)
                errors.append(self._error(f"direct_equity_holdings:{code}:{year}", exc))
        return [], None, errors

    @classmethod
    def _split_target_fund_allocation(
        cls,
        rows: list[dict[str, object]],
        target: TargetFund,
    ) -> list[dict[str, object]]:
        weight = target.get("weight_pct")
        if weight is None:
            return rows
        output: list[dict[str, object]] = [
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
    def _empty_holdings(*, is_fund_of_funds: bool) -> _Holdings:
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
    def _is_fund_of_funds(row: Mapping[str, object]) -> bool:
        text = f"{row.get('fund_name') or ''} {row.get('fund_type') or ''}".casefold()
        return "联接" in text or "fof" in text
