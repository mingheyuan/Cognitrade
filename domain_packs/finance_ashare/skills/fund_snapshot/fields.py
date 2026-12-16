"""Normalize provider fields before ranking funds and computing NAV risk."""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import NotRequired, TypedDict, cast

from domain_packs.finance_ashare.fund_master import FundSecurityMaster
from research_system.adapters.vendors.akshare_utils import (
    coerce_numeric,
    normalize_value,
)
from research_system.runtime.event_store import record_runtime_failure


class FundCandidate(TypedDict):
    fund_code: str
    fund_name: str
    fund_type: str | None
    as_of: str | None
    unit_nav: float | None
    accumulated_nav: float | None
    returns_pct: dict[str, float]
    fee_pct: float | None
    ranking_source: str | None
    data_gap: list[str]


class _FundScale(TypedDict):
    report_date: str
    subscriptions_100m_shares: float | None
    redemptions_100m_shares: float | None
    net_flow_100m_shares: float | None
    total_shares_100m: float | None
    net_assets_100m_cny: float | None
    reported_share_change_pct: float | None


class SecurityHolding(TypedDict):
    rank: int
    code: str
    name: str
    weight_pct: float | None
    shares_10k: NotRequired[float | None]
    market_value_10k: NotRequired[float | None]
    security_type: NotRequired[str]


class TargetFund(TypedDict, total=False):
    rank: int
    code: str
    name: str
    security_type: str
    weight_pct: float | None
    market_value_10k: float | None
    report_date: str | None
    report_id: str | None
    source_ref: str | None
    published_at: str | None
    content_hash: str | None


class _Nav(TypedDict):
    date: str
    nav: float


_CATEGORY_ALIASES = {
    "全部": "全部",
    "股票型": "股票型",
    "混合型": "混合型",
    "债券型": "债券型",
    "指数型": "指数型",
    "qdii": "QDII",
    "fof": "FOF",
    "lof": "LOF",
    "etf": "ETF",
}
_RETURN_FIELDS = {
    "daily": "日增长率",
    "week_1": "近1周",
    "month_1": "近1月",
    "month_3": "近3月",
    "month_6": "近6月",
    "year_1": "近1年",
    "year_2": "近2年",
    "year_3": "近3年",
    "year_to_date": "今年来",
    "since_inception": "成立来",
}


class FundFields:
    @classmethod
    def normalize_category(cls, value: object) -> str:
        text = str(value or "全部").strip()
        lowered = text.casefold()
        for alias, category in _CATEGORY_ALIASES.items():
            if alias.casefold() in lowered:
                return category
        return "全部"

    def _select_candidates(
        self,
        rows: Iterable[Mapping[str, object]],
        *,
        catalog: Mapping[str, Mapping[str, object]],
        requested_codes: list[str],
        category: str,
        limit: int,
        investment_cycle: str,
    ) -> list[FundCandidate]:
        normalized: list[FundCandidate] = []
        seen: set[str] = set()
        for raw in rows:
            code = FundSecurityMaster.normalize_code(self._first(raw, ("基金代码", "代码", "fund_code")))
            if not code or code in seen:
                continue
            identity = catalog.get(code, {})
            fund_type = (
                str(
                    identity.get("fund_type") or self._first(raw, ("基金类型", "类型", "fund_type")) or ""
                ).strip()
                or None
            )
            name = str(
                identity.get("fund_name")
                or self._first(raw, ("基金简称", "基金名称", "名称", "fund_name"))
                or code
            ).strip()
            if requested_codes and code not in requested_codes:
                continue
            if not requested_codes and not self._category_matches(category, name=name, fund_type=fund_type):
                continue
            seen.add(code)
            returns = {
                key: number
                for key, source_key in _RETURN_FIELDS.items()
                if (number := self._numeric(raw.get(source_key))) is not None
            }
            normalized.append(
                {
                    "fund_code": code,
                    "fund_name": name,
                    "fund_type": fund_type,
                    "as_of": self._date_value(self._first(raw, ("日期", "净值日期", "as_of"))),
                    "unit_nav": self._numeric(self._first(raw, ("单位净值", "unit_nav"))),
                    "accumulated_nav": self._numeric(self._first(raw, ("累计净值", "accumulated_nav"))),
                    "returns_pct": returns,
                    "fee_pct": self._percent_value(self._first(raw, ("手续费", "费率", "fee"))),
                    "ranking_source": "eastmoney_fund_ranking_via_akshare",
                    "data_gap": [],
                }
            )
        if requested_codes:
            order = {code: index for index, code in enumerate(requested_codes)}
            normalized.sort(key=lambda row: order[row["fund_code"]])
            return normalized[:limit]

        horizon = {"short_term": "month_3", "mid_term": "year_1", "long_term": "year_3"}.get(
            str(investment_cycle),
            "year_1",
        )
        normalized = [row for row in normalized if horizon in row["returns_pct"]]
        normalized.sort(
            key=lambda row: row["returns_pct"][horizon],
            reverse=True,
        )
        return normalized[:limit]

    @staticmethod
    def _category_matches(category: str, *, name: str, fund_type: str | None) -> bool:
        if category == "全部":
            return True
        haystack = f"{name} {fund_type or ''}".casefold()
        if category == "ETF":
            return "etf" in haystack
        if category == "LOF":
            return "lof" in haystack
        return category.casefold().replace("型", "") in haystack.replace("型", "")

    @classmethod
    def _normalize_overview(cls, payload: object) -> dict[str, object]:
        rows = cls._rows(payload)
        values: dict[str, object] = {}
        if rows and {"item", "value"}.issubset(rows[0]):
            values = {
                str(row.get("item") or "").strip(): normalize_value(row.get("value"))
                for row in rows
                if str(row.get("item") or "").strip()
            }
        elif rows:
            values = {str(key): normalize_value(value) for key, value in rows[0].items()}
        if not values:
            return {}
        normalized = {
            "fund_company": cls._first(values, ("基金公司", "管理人")),
            "fund_manager": cls._first(values, ("基金经理",)),
            "inception_date": cls._date_value(cls._first(values, ("成立时间", "成立日期"))),
            "latest_scale": normalize_value(cls._first(values, ("最新规模", "基金规模"))),
            "custodian": cls._first(values, ("托管银行", "托管人")),
            "investment_objective": cls._first(values, ("投资目标",)),
            "investment_strategy": cls._first(values, ("投资策略",)),
            "benchmark_definition": cls._first(values, ("业绩比较基准",)),
        }
        return normalized if any(value is not None and value != "" for value in normalized.values()) else {}

    @classmethod
    def _normalize_achievement(cls, payload: object) -> list[dict[str, object]]:
        raw_rows: list[dict[str, object]] = []
        if isinstance(payload, dict):
            for group, label in (
                ("stage_performance_list", "stage"),
                ("annual_performance_list", "annual"),
            ):
                raw_rows.extend(
                    {**item, "period_group": label}
                    for item in list(payload.get(group) or [])
                    if isinstance(item, dict)
                )
        else:
            raw_rows = cls._rows(payload)
        output: list[dict[str, object]] = []
        for raw in raw_rows:
            period = str(cls._first(raw, ("period_time", "周期", "period")) or "").strip()
            fund_return = cls._percent_value(
                cls._first(raw, ("self_nav", "本产品区间收益", "fund_return_pct"))
            )
            benchmark_return = cls._percent_value(
                cls._first(raw, ("standard_index_nav", "基准区间收益", "benchmark_return_pct"))
            )
            if not period or (fund_return is None and benchmark_return is None):
                continue
            output.append(
                {
                    "period": period,
                    "period_group": raw.get("period_group") or raw.get("业绩类型"),
                    "fund_return_pct": fund_return,
                    "benchmark_return_pct": benchmark_return,
                    "excess_return_pct": (
                        round(fund_return - benchmark_return, 6)
                        if fund_return is not None and benchmark_return is not None
                        else None
                    ),
                    "fund_max_drawdown_pct": cls._percent_value(
                        cls._first(raw, ("self_max_draw_down", "本产品最大回撤"))
                    ),
                    "benchmark_max_drawdown_pct": cls._percent_value(
                        cls._first(raw, ("standard_index_max_draw_down", "基准最大回撤"))
                    ),
                    "peer_rank": cls._first(raw, ("self_nav_rank", "周期收益同类排名")),
                }
            )
        return output

    @classmethod
    def _normalize_manager_tenures(cls, payload: object) -> list[dict[str, object]]:
        output: list[dict[str, object]] = []
        for raw in cls._rows(payload):
            manager = str(cls._first(raw, ("基金经理", "manager")) or "").strip()
            start_date = cls._date_value(cls._first(raw, ("起始期", "起始时间", "start_date")))
            end_value = cls._first(raw, ("截止期", "截止时间", "end_date"))
            end_text = str(end_value or "").strip()
            if not manager or not start_date:
                continue
            output.append(
                {
                    "manager": manager,
                    "managers": [item for item in manager.split() if item],
                    "start_date": start_date,
                    "end_date": None if end_text in {"", "至今"} else cls._date_value(end_value),
                    "current": end_text in {"", "至今"},
                    "tenure_text": cls._first(raw, ("任职期间", "任职天数", "tenure")),
                    "tenure_return_pct": cls._percent_value(
                        cls._first(raw, ("任职回报", "tenure_return_pct"))
                    ),
                }
            )
        output.sort(key=lambda row: str(row["start_date"]), reverse=True)
        return output

    @classmethod
    def _normalize_scale_history(cls, payload: object) -> list[_FundScale]:
        output: list[_FundScale] = []
        for raw in cls._rows(payload):
            report_date = cls._date_value(cls._first(raw, ("FSRQ", "日期", "截止日期", "report_date")))
            if not report_date:
                continue
            subscriptions = cls._amount_100m(raw, normalized_key="subscriptions_100m", raw_key="QJSG")
            redemptions = cls._amount_100m(raw, normalized_key="redemptions_100m", raw_key="QJSH")
            output.append(
                {
                    "report_date": report_date,
                    "subscriptions_100m_shares": subscriptions,
                    "redemptions_100m_shares": redemptions,
                    "net_flow_100m_shares": (
                        round(subscriptions - redemptions, 6)
                        if subscriptions is not None and redemptions is not None
                        else None
                    ),
                    "total_shares_100m": cls._amount_100m(
                        raw, normalized_key="total_shares_100m", raw_key="QMZFE"
                    ),
                    "net_assets_100m_cny": cls._amount_100m(
                        raw, normalized_key="net_assets_100m_cny", raw_key="QMJZC"
                    ),
                    "reported_share_change_pct": cls._percent_value(
                        cls._first(raw, ("ZFEBDL", "份额变动率", "reported_share_change_pct"))
                    ),
                }
            )
        output.sort(key=lambda row: str(row["report_date"]), reverse=True)
        return output[:20]

    @staticmethod
    def _scale_change(rows: list[_FundScale]) -> dict[str, object]:
        if not rows:
            return {}
        latest = rows[0]
        previous = rows[1] if len(rows) > 1 else None
        share_change = None
        asset_change = None
        if previous is not None:
            latest_shares = latest["total_shares_100m"]
            previous_shares = previous["total_shares_100m"]
            latest_assets = latest["net_assets_100m_cny"]
            previous_assets = previous["net_assets_100m_cny"]
            if latest_shares is not None and previous_shares is not None and previous_shares != 0:
                share_change = (latest_shares / previous_shares - 1) * 100
            if latest_assets is not None and previous_assets is not None and previous_assets != 0:
                asset_change = (latest_assets / previous_assets - 1) * 100
        return {
            "latest_report_date": latest["report_date"],
            "previous_report_date": previous["report_date"] if previous else None,
            "latest_total_shares_100m": latest["total_shares_100m"],
            "latest_net_assets_100m_cny": latest["net_assets_100m_cny"],
            "latest_net_flow_100m_shares": latest["net_flow_100m_shares"],
            "total_share_change_pct": round(share_change, 6) if share_change is not None else None,
            "net_asset_change_pct": round(asset_change, 6) if asset_change is not None else None,
            "status": "available" if previous else "data_gap",
        }

    @classmethod
    def _amount_100m(cls, row: Mapping[str, object], *, normalized_key: str, raw_key: str) -> float | None:
        normalized = cls._numeric(row.get(normalized_key))
        if normalized is not None:
            return normalized
        raw = cls._numeric(row.get(raw_key))
        return round(raw / 100_000_000, 8) if raw is not None else None

    @classmethod
    def _normalize_holdings(cls, payload: object) -> tuple[list[SecurityHolding], str | None]:
        period: str | None = None
        if isinstance(payload, list) and payload and isinstance(payload[0], dict) and "rows" in payload[0]:
            period = str(payload[0].get("period") or "").strip() or None
            raw_rows = list(payload[0].get("rows") or [])
        else:
            raw_rows = cls._rows(payload)
            periods = [str(row.get("季度") or "").strip() for row in raw_rows if row.get("季度")]
            if periods:

                def period_key(value: str) -> tuple[int, int, str]:
                    quarter = re.search(r"(20\d{2}).*?([1-4])季度", value)
                    if quarter:
                        return int(quarter.group(1)), int(quarter.group(2)), value
                    calendar_date = re.search(r"(20\d{2})[-年](\d{1,2})", value)
                    if calendar_date:
                        month = int(calendar_date.group(2))
                        return int(calendar_date.group(1)), max(1, min((month - 1) // 3 + 1, 4)), value
                    return 0, 0, value

                period = max(dict.fromkeys(periods), key=period_key)
                raw_rows = [row for row in raw_rows if str(row.get("季度") or "").strip() == period]
        normalized: list[SecurityHolding] = []
        for index, row in enumerate(raw_rows, start=1):
            code = str(cls._first(row, ("股票代码", "证券代码", "code")) or "").strip()
            name = str(cls._first(row, ("股票名称", "证券简称", "name")) or "").strip()
            if not code or not name:
                continue
            normalized.append(
                {
                    "rank": int(cls._numeric(cls._first(row, ("序号", "rank"))) or index),
                    "code": code,
                    "name": name,
                    "weight_pct": cls._percent_value(
                        cls._first(
                            row,
                            (
                                "占净值比例",
                                "占净值 比例",
                                "占净值比例（%）",
                                "占净值比例(%)",
                                "比例",
                                "weight",
                                "weight_pct",
                            ),
                        )
                    ),
                    "shares_10k": cls._numeric(
                        cls._first(row, ("持股数", "持股数 （万股）", "持股数（万股）"))
                    ),
                    "market_value_10k": cls._numeric(
                        cls._first(
                            row,
                            (
                                "持仓市值",
                                "持仓市值 （万元人民币）",
                                "持仓市值 （万元）",
                                "持仓市值（万元）",
                            ),
                        )
                    ),
                }
            )
        normalized.sort(key=lambda item: item["rank"])
        return normalized, period

    @classmethod
    def _normalize_target_fund(cls, payload: object) -> TargetFund:
        row = dict(payload) if isinstance(payload, dict) else {}
        code = FundSecurityMaster.normalize_code(row.get("code"))
        name = str(row.get("name") or "").strip()
        if not code or not name:
            return {}
        return {
            "rank": 1,
            "code": code,
            "name": name,
            "security_type": "fund",
            "weight_pct": cls._percent_value(row.get("weight_pct")),
            "market_value_10k": cls._numeric(row.get("market_value_10k")),
            "report_date": cls._date_value(row.get("report_date")),
            "report_id": str(row.get("report_id") or "").strip() or None,
            "source_ref": str(row.get("source_ref") or "").strip() or None,
            "published_at": cls._date_value(row.get("published_at")),
            "content_hash": str(row.get("content_hash") or "").strip() or None,
        }

    @classmethod
    def _normalize_asset_holdings(
        cls,
        payload: object,
    ) -> tuple[
        list[dict[str, object]],
        list[SecurityHolding],
        list[SecurityHolding],
        str | None,
    ]:
        data = dict(payload) if isinstance(payload, dict) else {}
        if isinstance(data.get("data"), dict):
            data = dict(data["data"])
        period = cls._date_value(data.get("source") or data.get("source_mark"))
        allocation: list[dict[str, object]] = []
        for raw in list(data.get("chart_list") or []):
            if not isinstance(raw, dict):
                continue
            asset_type = str(raw.get("type") or "").strip().casefold()
            label = str(raw.get("type_desc") or "").strip()
            weight = cls._percent_value(raw.get("percent"))
            if not asset_type or not label or weight is None:
                continue
            allocation.append(
                {
                    "asset_type": asset_type,
                    "label": label,
                    "weight_pct": weight,
                }
            )

        def normalize_security_rows(
            rows: object,
            *,
            security_type: str,
        ) -> list[SecurityHolding]:
            output: list[SecurityHolding] = []
            for index, raw in enumerate(list(cast(Iterable[object], rows)) if rows else (), start=1):
                if not isinstance(raw, dict):
                    continue
                code = str(cls._first(raw, ("code", "股票代码", "债券代码")) or "").strip()
                name = str(cls._first(raw, ("name", "股票名称", "债券名称")) or "").strip()
                if not code or not name:
                    continue
                output.append(
                    {
                        "rank": index,
                        "code": code,
                        "name": name,
                        "security_type": security_type,
                        "weight_pct": cls._percent_value(
                            cls._first(raw, ("percent_double", "percent", "weight_pct"))
                        ),
                    }
                )
            return output

        return (
            allocation,
            normalize_security_rows(data.get("stock_list"), security_type="equity"),
            normalize_security_rows(data.get("bond_list"), security_type="bond"),
            period,
        )

    @classmethod
    def _normalize_nav(
        cls,
        payload: object,
        *,
        max_rows: int | None = 756,
    ) -> list[_Nav]:
        rows: list[_Nav] = []
        for raw in cls._rows(payload):
            nav = cls._numeric(cls._first(raw, ("单位净值", "净值", "close", "nav")))
            nav_date = cls._date_value(cls._first(raw, ("净值日期", "日期", "date")))
            if nav is None or nav <= 0 or not nav_date:
                continue
            rows.append({"date": nav_date, "nav": nav})
        rows.sort(key=lambda row: str(row["date"]))
        return rows[-max_rows:] if max_rows is not None else rows

    @staticmethod
    def _risk_metrics(rows: list[_Nav]) -> dict[str, object]:
        values = [row["nav"] for row in rows]
        if len(values) < 2:
            return {}
        peak = values[0]
        max_drawdown = 0.0
        returns: list[float] = []
        previous = values[0]
        for value in values[1:]:
            peak = max(peak, value)
            if peak > 0:
                max_drawdown = min(max_drawdown, value / peak - 1.0)
            if previous > 0:
                returns.append(value / previous - 1.0)
            previous = value
        volatility = statistics.stdev(returns) * math.sqrt(252) * 100 if len(returns) >= 2 else None
        return {
            "observation_count": len(values),
            "max_drawdown_pct": round(max_drawdown * 100, 4),
            "annualized_volatility_pct": round(volatility, 4) if volatility is not None else None,
            "period_return_pct": round((values[-1] / values[0] - 1.0) * 100, 4),
            "period_start": rows[0]["date"],
            "period_end": rows[-1]["date"],
        }

    @staticmethod
    def _rows(payload: object) -> list[dict[str, object]]:
        if payload is None:
            return []
        # Third-party table loaders may return a frame or a record sequence.
        if hasattr(payload, "to_dict"):
            return [dict(row) for row in payload.to_dict("records")]
        return [dict(row) for row in cast(Iterable[object], payload) if isinstance(row, dict)]

    @staticmethod
    def _first(row: Mapping[str, object], keys: tuple[str, ...]) -> object:
        for key in keys:
            if key in row and row[key] not in (None, ""):
                return row[key]
        return None

    @staticmethod
    def _numeric(value: object) -> float | None:
        number = coerce_numeric(value)
        return round(float(number), 8) if number is not None and math.isfinite(float(number)) else None

    @classmethod
    def _percent_value(cls, value: object) -> float | None:
        if value is None:
            return None
        text = str(normalize_value(value)).strip()
        return cls._numeric(text.replace("%", ""))

    @staticmethod
    def _date_value(value: object) -> str | None:
        normalized = normalize_value(value)
        if normalized is None:
            return None
        # Unboxed SDK temporal scalars may expose their own ISO representation.
        if hasattr(normalized, "isoformat"):
            return cast(str, normalized.isoformat())
        text = str(normalized).strip()
        return text or None

    @staticmethod
    def _calendar_date(value: object) -> date | None:
        normalized = normalize_value(value)
        if normalized is None:
            return None
        if isinstance(normalized, datetime):
            return normalized.date()
        if isinstance(normalized, date):
            return normalized
        text = str(normalized).strip()
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            # An unparseable disclosure date cannot establish a historical cutoff.
            record_runtime_failure("fund.disclosure_date", exc)
            return None

    @classmethod
    def _holding_period_end(cls, value: object) -> date | None:
        text = str(value or "").strip()
        explicit = re.search(
            r"(?<!\d)(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})(?:日)?(?!\d)",
            text,
        )
        if explicit:
            try:
                return date(
                    int(explicit.group(1)),
                    int(explicit.group(2)),
                    int(explicit.group(3)),
                )
            except ValueError as exc:
                # An invalid explicit date must not be reinterpreted as a quarter.
                record_runtime_failure("fund.holding_period", exc)
                return None
        quarter = re.search(
            r"(?<!\d)(20\d{2})\s*年?\s*(?:第\s*)?([1-4一二三四])\s*(?:季度|季)",
            text,
        ) or re.search(r"(?<!\d)(20\d{2})\s*年?\s*[Qq]([1-4])(?!\d)", text)
        if quarter is None:
            return None
        quarter_number = {"一": 1, "二": 2, "三": 3, "四": 4}.get(
            quarter.group(2),
            int(quarter.group(2)) if quarter.group(2).isdigit() else 0,
        )
        month_day = {
            1: (3, 31),
            2: (6, 30),
            3: (9, 30),
            4: (12, 31),
        }.get(quarter_number)
        return date(int(quarter.group(1)), *month_day) if month_day is not None else None

    @classmethod
    def _report_period_end(cls, title: str) -> date | None:
        text = str(title or "").strip()
        quarter = re.search(r"(20\d{2})\s*年\s*第\s*([1-4一二三四])\s*季度报告", text)
        if quarter:
            return cls._holding_period_end(f"{quarter.group(1)}年第{quarter.group(2)}季度")
        half_year = re.search(r"(20\d{2})\s*年\s*(?:中期|半年度)报告", text)
        if half_year:
            return date(int(half_year.group(1)), 6, 30)
        annual = re.search(r"(20\d{2})\s*年\s*年度报告", text)
        if annual:
            return date(int(annual.group(1)), 12, 31)
        return None

    @staticmethod
    def _error(stage: str, exc: Exception) -> dict[str, str]:
        return {"stage": stage, "error_type": exc.__class__.__name__}

    @staticmethod
    def _historical_error(
        stage: str,
        exc: Exception,
        *,
        retryable: bool,
    ) -> dict[str, object]:
        return {
            "stage": stage,
            "error_type": exc.__class__.__name__,
            "retryable": retryable,
        }

    @classmethod
    def _unique_codes(cls, values: list[str]) -> list[str]:
        result: list[str] = []
        for value in values:
            code = FundSecurityMaster.normalize_code(value)
            if code and code not in result:
                result.append(code)
        return result
