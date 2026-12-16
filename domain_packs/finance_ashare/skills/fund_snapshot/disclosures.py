"""Select reports published by a cutoff and bind holdings to their text."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import TypedDict

from domain_packs.finance_ashare.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.skills.fund_snapshot.fields import (
    FundFields,
    TargetFund,
)


class PeriodicReport(TypedDict):
    report_id: str
    title: str
    published_at: str
    period_end: date
    content_ref: str


def _find_target_identity(compact: str) -> tuple[str, str] | None:
    for heading in re.finditer(r"目标基金\s*基本情况", compact):
        section = compact[heading.end() : heading.end() + 4_000]
        next_heading = re.search(
            r"目标基金\s*产品说明|\s\d+\.\d+(?:\.\d+)?\s+[\u4e00-\u9fff]",
            section,
        )
        if next_heading:
            section = section[: next_heading.start()]
        code_match = re.search(r"基金主代码\s*(\d{6})", section)
        name_match = re.search(r"基金名称\s+(.+?)\s+基金主代码", section)
        if code_match and name_match:
            return code_match.group(1), re.sub(r"\s+", "", name_match.group(1))
    return None


def _find_target_position(compact: str, target_code: str, target_name: str) -> tuple[str, str] | None:
    target_name_stem = re.split(
        r"交易型|开放式|证券投资基金|ETF",
        target_name,
        maxsplit=1,
    )[0]
    for heading in re.finditer(r"期末投资目标基金明细", compact):
        section = compact[heading.end() : heading.end() + 8_000]
        next_heading = re.search(
            r"\s\d+\.\d+(?:\.\d+)?\s+[\u4e00-\u9fff]",
            section,
        )
        if next_heading:
            section = section[: next_heading.start()]
        # A table-of-contents occurrence has no disclosed row.  Require the
        # actual target identity plus the market-value/weight pair so the
        # first heading cannot shadow the report body.
        compact_section = re.sub(r"\s+", "", section)
        if (
            target_code not in compact_section
            and target_name not in compact_section
            and (len(target_name_stem) < 6 or target_name_stem not in compact_section)
        ):
            continue
        value_match = re.search(
            r"([0-9][0-9,]*\.\d{2})\s+([0-9]{1,3}(?:\.\d+)?)",
            section,
        )
        if value_match:
            return value_match.group(1), value_match.group(2)
    return None


class FundDisclosures(FundFields):
    announcement_loader: Callable[[str], object]

    @staticmethod
    def _asset_report_dates(preferred_period: str | None) -> list[str]:
        report_dates: list[str] = []
        match = re.search(r"(20\d{2}).*?([1-4])季度", str(preferred_period or ""))
        quarter_ends = {1: "0331", 2: "0630", 3: "0930", 4: "1231"}
        if match:
            report_dates.append(f"{match.group(1)}{quarter_ends[int(match.group(2))]}")
        today = datetime.now(UTC).date()
        completed_quarter = (today.month - 1) // 3
        year = today.year
        if completed_quarter == 0:
            year -= 1
            completed_quarter = 4
        for offset in range(12):
            quarter_index = completed_quarter - offset
            candidate_year = year + (quarter_index - 1) // 4
            candidate_quarter = (quarter_index - 1) % 4 + 1
            report_dates.append(f"{candidate_year}{quarter_ends[candidate_quarter]}")
        return list(dict.fromkeys(report_dates))

    def _periodic_report_refs(
        self,
        code: str,
        *,
        as_of_date: date,
    ) -> list[PeriodicReport]:
        reports: list[PeriodicReport] = []
        for row in self._rows(self.announcement_loader(code)):
            report_id = str(row.get("报告ID") or "").strip()
            title = str(row.get("公告标题") or "").strip()
            published = self._calendar_date(row.get("公告日期"))
            period_end = self._report_period_end(title)
            if (
                not report_id
                or published is None
                or period_end is None
                or published > as_of_date
                or period_end > as_of_date
            ):
                continue
            reports.append(
                {
                    "report_id": report_id,
                    "title": title,
                    "published_at": published.isoformat(),
                    "period_end": period_end,
                    "content_ref": f"https://pdf.dfcfw.com/pdf/H2_{report_id}_1.pdf",
                }
            )
        reports.sort(
            key=lambda item: (
                item["period_end"],
                item["published_at"],
                item["report_id"],
            ),
            reverse=True,
        )
        return reports

    @classmethod
    def _verify_report_rows(
        cls,
        rows: Sequence[Mapping[str, object]],
        *,
        text: str,
        period_end: date,
        fund_code: str,
    ) -> None:
        searchable = re.sub(r"\s+", " ", text)
        compact = re.sub(r"\s+", "", text)
        cls._verify_report_fund_code(searchable, fund_code)
        period_markers = {
            period_end.strftime("%Y年%m月%d日")
            .replace("月0", "月")
            .replace("年0", "年")
            .replace("日0", "日"),
            f"{period_end.year}年{period_end.month}月{period_end.day}日",
            period_end.isoformat(),
        }
        if not any(marker in compact for marker in period_markers):
            raise ValueError("official report period does not match holdings period")
        if len(rows) < 10:
            raise ValueError("official report verification requires at least ten holdings")

        mismatches: list[str] = []
        # Every candidate returned to the adapter must be bound to this report.
        # The adapter is allowed to skip unsupported/duplicate securities while
        # selecting ten A-shares, so checking only the first ten would leave
        # later fallback candidates unaudited.
        for row in rows:
            code = str(row.get("code") or "").strip()
            name = re.sub(r"\s+", "", str(row.get("name") or ""))
            expected_weight = cls._numeric(row.get("weight_pct"))
            if not code or not name or expected_weight is None:
                mismatches.append(code or "missing_identity")
                continue
            verified = False
            for match in re.finditer(re.escape(code), searchable):
                window = searchable[match.start() : match.start() + 320]
                if name not in re.sub(r"\s+", "", window):
                    continue
                values = [float(value) for value in re.findall(r"(?<!\d)(\d{1,3}(?:\.\d+))(?!\d)", window)]
                if any(abs(value - expected_weight) <= 0.011 for value in values):
                    verified = True
                    break
            if not verified:
                mismatches.append(code)
        if mismatches:
            raise ValueError("official report holdings mismatch: " + ",".join(mismatches))

    @staticmethod
    def _verify_report_fund_code(text: str, fund_code: str) -> None:
        """Require the requested share class to be identified by the report."""

        code = FundSecurityMaster.normalize_code(fund_code)
        searchable = re.sub(r"\s+", " ", str(text or ""))
        if not code:
            raise ValueError("requested fund code is invalid")
        labels = ("基金主代码", "基金代码", "交易代码", "下属分级基金")
        for match in re.finditer(rf"(?<!\d){re.escape(code)}(?!\d)", searchable):
            context = searchable[max(0, match.start() - 180) : match.start()]
            if any(label in context for label in labels):
                return
        raise ValueError(f"official report does not identify requested fund code {code}")

    @classmethod
    def _parse_target_fund_report(
        cls,
        text: str,
        *,
        report_id: str,
        source_ref: str,
    ) -> TargetFund:
        compact = re.sub(r"\s+", " ", text)
        identity = _find_target_identity(compact)
        if identity is None:
            return {}
        target_code, target_name = identity
        holding_value = _find_target_position(compact, target_code, target_name)
        if holding_value is None:
            return {}
        market_value, weight = holding_value
        report_period_match = re.search(
            r"本报告期自\s*(20\d{2})\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
            r"\s*起至\s*(?:20\d{2}\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日",
            compact[:4000],
        )
        report_date_match = report_period_match or re.search(
            r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
            compact[:4000],
        )
        report_date = None
        if report_date_match:
            report_date = (
                f"{int(report_date_match.group(1)):04d}-"
                f"{int(report_date_match.group(2)):02d}-"
                f"{int(report_date_match.group(3)):02d}"
            )
        return {
            "code": target_code,
            "name": target_name,
            "weight_pct": cls._percent_value(weight),
            "market_value_10k": round(float(market_value.replace(",", "")) / 10_000, 6),
            "report_date": report_date,
            "report_id": report_id,
            "source_ref": source_ref,
        }
