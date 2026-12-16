"""Finance Pack-owned implementations of the UZI research semantics.

The source project is used as a methodology reference only.  This module has
no import or runtime dependency on the temporary UZI checkout or its CLI.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import NamedTuple, cast

from domain_packs.finance_ashare.subagents.uzi_financial_features import (
    FinancialFeatures,
    FinancialFields,
    parse_financial_section,
)
from domain_packs.finance_ashare.subagents.uzi_kline_features import (
    derive_kline_features,
    read_quote_metric,
)
from domain_packs.finance_ashare.subagents.uzi_panel_registry import (
    PANEL_REGISTRY,
)
from domain_packs.finance_ashare.subagents.uzi_panel_rules import evaluate_investor
from domain_packs.finance_ashare.subagents.uzi_quick_scan import (
    ScanVote,
    parse_scan_risks,
    render_scan,
    summarize_votes,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.common.numbers import parse_percentage_points
from research_system.common.timeutil import parse_digit_date

UZI_METHOD_VERSION = "3.9.4-adapted"
UZI_SOURCE_COMMIT = "1306528f989987a79547d550f206ad93e48c5772"

_PROFILES: dict[str, dict[str, object]] = {
    "lite": {
        "depth": "lite",
        "label_cn": "速判模式",
        "estimated_minutes": "1-2 分钟",
        "estimated_duration_seconds": 120,
        "deadline_policy": "unbounded",
        "ddg_budget": 0,
        "industry_dynamic_lookup": False,
        "playwright_mode": "off",
        "playwright_dimensions": [],
        "investors_count": 66,
        "declared_investors_count": 10,
        "enable_bull_bear_debate": False,
        "institutional_methods": ["dcf"],
        "methods": ["dcf"],
        "enable_segmental_model": False,
        "enable_owner_earnings": False,
        "enable_narrative_gap": False,
        "fund_stats_top_n": 5,
        "fund_lite_list_enabled": False,
        "require_qualitative_deep_dive": False,
        "self_review_block_warnings": False,
        "fetchers_enabled": [
            "0_basic", "1_financials", "2_kline", "10_valuation",
            "11_governance", "15_events", "16_lhb",
        ],
        "snapshot_types": [
            "market",
            "fundamental",
            "kline",
            "macro",
            "peers",
            "chain",
            "research",
            "industry",
            "materials",
            "futures",
            "valuation",
            "governance",
            "capital_flow",
            "policy",
            "moat",
            "events",
            "lhb",
            "sentiment",
            "trap",
            "contests",
            # UZI 3.9.4 root v3 collection traverses the complete 22-entry
            # registry for every depth.  ``fetchers_enabled`` remains the
            # lite profile's seven expected/self-review dimensions; the
            # snapshot transport must still preserve every collected result.
            "fund_holders",
            "similar_stocks",
        ],
        "allowed_capability_tags": ["profile:lite"],
    },
    "medium": {
        "depth": "medium",
        "label_cn": "标准分析",
        "estimated_minutes": "5-8 分钟",
        "estimated_duration_seconds": 480,
        "deadline_policy": "unbounded",
        "ddg_budget": 30,
        "industry_dynamic_lookup": True,
        "playwright_mode": "opt-in",
        "playwright_dimensions": ["peers", "materials", "events", "sentiment", "industry", "moat"],
        "investors_count": 66,
        "declared_investors_count": 51,
        "enable_bull_bear_debate": False,
        "institutional_methods": [
            "dcf", "comps", "lbo", "three_statement", "merger",
            "initiating", "earnings", "catalysts", "thesis", "morning",
            "screen", "sector", "ic_memo", "porter_bcg", "dd",
            "unit_economics", "portfolio_rebalance",
        ],
        "methods": [
            "dcf", "comps", "quick_lbo", "three_statement", "accretion_dilution",
            "initiation_report", "earnings_review", "catalyst_calendar", "thesis_tracker",
            "morning_note", "stock_screen", "sector_research", "ic_memo", "porter_bcg",
            "dd_checklist", "unit_economics", "portfolio_rebalance",
        ],
        "enable_segmental_model": False,
        "enable_owner_earnings": False,
        "enable_narrative_gap": False,
        "fund_stats_top_n": 20,
        "fund_lite_list_enabled": True,
        "require_qualitative_deep_dive": True,
        "self_review_block_warnings": False,
        "fetchers_enabled": [
            "0_basic", "1_financials", "2_kline", "3_macro", "4_peers", "5_chain",
            "6_research", "7_industry", "8_materials", "9_futures", "10_valuation",
            "11_governance", "12_capital_flow", "13_policy", "14_moat", "15_events",
            "16_lhb", "17_sentiment", "18_trap", "19_contests",
        ],
        "snapshot_types": [
            "market",
            "fundamental",
            "kline",
            "macro",
            "peers",
            "chain",
            "research",
            "industry",
            "materials",
            "futures",
            "valuation",
            "governance",
            "capital_flow",
            "policy",
            "moat",
            "events",
            "lhb",
            "sentiment",
            "trap",
            "contests",
            "fund_holders",
            "similar_stocks",
        ],
        "allowed_capability_tags": ["profile:lite", "profile:medium"],
    },
    "deep": {
        "depth": "deep",
        "label_cn": "深度研究",
        "estimated_minutes": "15-20 分钟",
        "estimated_duration_seconds": 1200,
        "deadline_policy": "unbounded",
        "ddg_budget": 60,
        "industry_dynamic_lookup": True,
        "playwright_mode": "default_subject_to_sensitive_source_policy",
        "playwright_dimensions": ["peers", "materials", "events", "sentiment", "industry", "moat", "macro", "policy", "trap", "contests"],
        "investors_count": 66,
        "declared_investors_count": 51,
        "enable_bull_bear_debate": True,
        "institutional_methods": [
            "dcf", "comps", "lbo", "three_statement", "merger",
            "initiating", "earnings", "catalysts", "thesis", "morning",
            "screen", "sector", "ic_memo", "porter_bcg", "dd",
            "unit_economics", "portfolio_rebalance", "segmental",
        ],
        "methods": [
            "dcf",
            "comps",
            "three_statement",
            "quick_lbo",
            "accretion_dilution",
            "initiation_report",
            "earnings_review",
            "catalyst_calendar",
            "thesis_tracker",
            "morning_note",
            "stock_screen",
            "sector_research",
            "ic_memo",
            "porter_bcg",
            "dd_checklist",
            "unit_economics",
            "portfolio_rebalance",
            "segmental",
        ],
        "enable_segmental_model": True,
        "enable_owner_earnings": True,
        "enable_narrative_gap": True,
        "fund_stats_top_n": 100,
        "fund_lite_list_enabled": True,
        "require_qualitative_deep_dive": True,
        "self_review_block_warnings": True,
        "fetchers_enabled": [
            "0_basic", "1_financials", "2_kline", "3_macro", "4_peers", "5_chain",
            "6_research", "7_industry", "8_materials", "9_futures", "10_valuation",
            "11_governance", "12_capital_flow", "13_policy", "14_moat", "15_events",
            "16_lhb", "17_sentiment", "18_trap", "19_contests",
        ],
        "snapshot_types": [
            "market",
            "fundamental",
            "kline",
            "macro",
            "peers",
            "chain",
            "research",
            "industry",
            "materials",
            "futures",
            "valuation",
            "governance",
            "capital_flow",
            "policy",
            "moat",
            "events",
            "lhb",
            "sentiment",
            "trap",
            "contests",
            "fund_holders",
            "similar_stocks",
        ],
        "allowed_capability_tags": ["profile:lite", "profile:medium", "profile:deep"],
    },
}

_PANEL_PERSPECTIVES = (
    ("value", "价值视角", "关注价格、安全边际和可验证现金流", ("pe", "pb", "fcf")),
    ("quality", "质量视角", "关注盈利质量、现金流和负债约束", ("roe", "fcf", "debt_ratio")),
    ("growth", "成长视角", "关注收入增长和利润扩张证据", ("revenue_growth", "profit_growth", "net_margin")),
    ("trend", "趋势视角", "关注价格动量和市场确认", ("pct_change", "amount", "price")),
    ("macro", "宏观视角", "关注周期暴露和估值承受力", ("pe", "revenue_growth", "debt_ratio")),
    ("risk", "风险视角", "优先识别数据缺口和下行约束", ("debt_ratio", "fcf", "notice_count")),
    ("china_value", "中国价投视角", "结合本土行业和治理证据审视长期质量", ("roe", "net_margin", "governance")),
    ("quant", "量化视角", "关注可重复的指标组合而非单点叙事", ("pe", "pct_change", "amount")),
    ("industry", "产业链视角", "关注行业位置和经营数据的相互验证", ("revenue_growth", "margin", "sector")),
    ("contrarian", "逆向视角", "寻找市场价格与基本面之间的可解释偏差", ("pe", "pb", "risk")),
)

_AI_CHAIN_KEYWORDS = (
    "光模块", "光芯片", "cpo", "光引擎", "硅光", "光通信", "光器件", "激光器", "eml", "vcsel",
    "hbm", "cowos", "先进封装", "封装基板", "abf", "载板", "inp", "磷化铟", "砷化镓", "化合物半导体", "衬底", "外延",
    "pcb", "高速铜", "铜连接", "铜缆", "连接器", "液冷", "散热", "电源", "bbu", "pdu", "交换机", "算力",
    "ai 芯片", "asic", "gpu", "risc-v", "存储", "ddr", "ai server", "ai 服务器", "数据中心", "data center",
    "半导体设备", "光刻", "刻蚀", "薄膜沉积", "量测", "测试机", "分选机",
    "光学", "光电子", "光学元件", "光波导", "摄像模组", "增强现实", "虚拟现实", "ar眼镜", "micro-led",
    "人形机器人", "具身智能", "humanoid", "机器人", "robot", "谐波减速器", "rv减速器", "精密减速器",
    "行星滚柱丝杠", "滚柱丝杠", "灵巧手", "机械臂", "关节模组", "执行器", "actuator", "空心杯电机",
    "六维力", "力传感器", "触觉传感器", "电子皮肤",
)


def select_profile(inputs: Mapping[str, object]) -> dict[str, object]:
    supplied = next(
        (
            inputs.get(key)
            for key in ("research_profile", "depth", "profile")
            if str(inputs.get(key) or "").strip()
        ),
        None,
    )
    if supplied is None:
        raise ValueError("research_profile is required; choose lite, medium or deep")
    requested = str(supplied).strip().lower()
    if requested not in _PROFILES:
        raise ValueError("research_profile must be lite, medium or deep")
    selected = requested
    profile = dict(_PROFILES[selected])
    profile["requested"] = requested
    profile["selected"] = selected
    profile["selection_reason"] = "用户显式指定研究深度"
    profile["source_commit"] = UZI_SOURCE_COMMIT
    # Cognitrade's analyze graph is the interactive/full Agent path from the
    # upstream SKILL.md.  The separate ``quick_scan`` intent is the only quick
    # path and never enters this profile contract.  Keep depth-specific data
    # budgets and institutional methods, while making the Agent hard gates
    # explicit instead of silently treating lite/medium as script-only runs.
    profile["agent_workflow"] = {
        "mode": "full",
        "persona_roleplay_required": True,
        "qualitative_deep_dive_required": True,
        "all_dimension_review_required": True,
        "quick_path": "quick_scan_intent_only",
    }
    return profile


def _parse_currency_symbol(currency: str | None, market_code: str | None = None) -> str:
    normalized = str(currency or "").strip().upper()
    symbols = {
        "CNY": "¥",
        "HKD": "HK$",
        "USD": "$",
        "EUR": "€",
        "GBP": "£",
        "JPY": "JP¥",
        "KRW": "₩",
        "TWD": "NT$",
        "SGD": "S$",
        "CAD": "C$",
        "AUD": "A$",
        "CHF": "CHF ",
        "SEK": "SEK ",
        "NOK": "NOK ",
        "DKK": "DKK ",
        "BRL": "R$",
        "MXN": "MX$",
        "INR": "₹",
        "IDR": "Rp",
        "MYR": "RM",
        "NZD": "NZ$",
        "ZAR": "R",
        "ILS": "₪",
        "PLN": "zł",
        "CZK": "Kč",
        "HUF": "Ft",
        "THB": "฿",
    }
    if normalized in symbols:
        return symbols[normalized]
    return {"A": "¥", "H": "HK$", "U": "$"}.get(
        str(market_code or "").upper(), f"{normalized} " if normalized else ""
    )


class _Snapshot(NamedTuple):
    row: dict[str, object]
    facts: dict[str, object]


class _SymbolSnapshots:
    def __init__(self, rows: Sequence[object], symbol: str) -> None:
        self.symbol = symbol
        self.matches: list[_Snapshot] = []
        self.grouped: dict[str, _Snapshot] = {}
        for row in rows:
            if isinstance(row, dict) and str(row.get("symbol") or "") == symbol:
                facts = row.get("facts")
                snapshot = _Snapshot(row, facts if isinstance(facts, dict) else {})
                self.matches.append(snapshot)
                self.grouped[str(row.get("snapshot_type") or "unknown")] = snapshot

    def facts(self, kind: str) -> dict[str, object]:
        snapshot = self.grouped.get(kind)
        return snapshot.facts if snapshot is not None else {}

    def snapshot_date(self, kind: str) -> object:
        snapshot = self.grouped.get(kind)
        return snapshot.row.get("snapshot_date") if snapshot is not None else None

    def parse_market_source(self) -> bool:
        market = self.grouped.get("market")
        if market is None:
            return False
        return bool(dict(cast(Mapping[str, object], market.row.get("source") or {})))

    def identity(self) -> tuple[str, str]:
        # The original display period only includes snapshots up to the first resolved name.
        name = self.symbol
        dates: list[str] = []
        for match in self.matches:
            snapshot = match.row
            snapshot_date = str(
                snapshot.get("snapshot_date") or snapshot.get("data_period") or ""
            ).strip()
            if snapshot_date:
                dates.append(snapshot_date)
            facts = match.facts
            info = parse_financial_section(facts, "info", "company_info")
            for candidate in (
                snapshot.get("name"),
                snapshot.get("company_name"),
                info.get("name"),
                info.get("company_name"),
                info.get("股票简称"),
                info.get("名称"),
                info.get("longName"),
                info.get("shortName"),
            ):
                if str(candidate or "").strip():
                    name = str(candidate).strip()
                    break
            if name != self.symbol:
                break
        return name, max(dates) if dates else ""


def _parse_observations(raw: object) -> list[dict[str, object]]:
    return [row for row in cast(Iterable[object], raw or []) if isinstance(row, dict)]


def _parse_report_text(reports: list[dict[str, object]], *keys: str) -> list[str]:
    results = []
    for report in reports:
        value = next((report[key] for key in keys if report.get(key)), None)
        if value and (text := str(value).strip()):
            results.append(text)
    return results


class _Research:
    def __init__(self, facts: dict[str, object], name: str, symbol: str, eps: float | None) -> None:
        reports = _parse_observations(facts.get("reports"))
        self.reports = reports
        self.name = name
        if name == symbol:
            names = _parse_report_text(reports, "股票简称", "name")
            if names:
                self.name = names[0]
        brokers = set(_parse_report_text(reports, "机构", "broker"))
        ratings = _parse_report_text(reports, "东财评级", "评级", "rating")
        self.coverage = len(brokers) if reports else None
        self.buy_rating_pct = (
            sum(1 for rating in ratings if "买入" in rating or "增持" in rating) / len(ratings) * 100
            if ratings
            else None
        )
        consensus_eps_2026_values = [
            value
            for row in reports
            if (
                value := parse_percentage_points(
                    row.get("2026-盈利预测-收益") or row.get("consensus_eps_2026")
                )
            )
            is not None
        ]
        consensus_eps_2026 = (
            sum(consensus_eps_2026_values) / len(consensus_eps_2026_values)
            if consensus_eps_2026_values
            else None
        )
        self.consensus_growth = (
            (consensus_eps_2026 / eps - 1) * 100
            if consensus_eps_2026 is not None and eps not in (None, 0)
            else None
        )

    def parse_industry(self, facts: Mapping[str, object], info: Mapping[str, object]) -> str:
        return str(
            facts.get("industry")
            or cast(Mapping[str, object], facts.get("resolved_sector") or {}).get("sector_name")
            or next((row.get("行业") for row in self.reports if row.get("行业")), "")
            or info.get("所属行业")
            or ""
        ).strip()


def _parse_sentiment_heat(sentiment: dict[str, object], snapshot_date: object) -> float | None:
    items = sentiment.get("hot_rank_latest")
    rows = items if isinstance(items, list) else ()
    sentiment_items = {
        str(row.get("item")): row.get("value")
        for row in rows
        if isinstance(row, dict) and str(row.get("item") or "").strip()
    }
    sentiment_rank = parse_percentage_points(sentiment_items.get("rank"))
    sentiment_universe = parse_percentage_points(sentiment_items.get("marketAllCount"))
    sentiment_calc_date = parse_digit_date(sentiment_items.get("calcTime"))
    sentiment_snapshot_date = parse_digit_date(snapshot_date)
    sentiment_is_fresh = sentiment_calc_date is not None and (
        sentiment_snapshot_date is None
        or abs((sentiment_snapshot_date - sentiment_calc_date).days) <= 7
    )
    return (
        max(
            0.0,
            min(100.0, (sentiment_universe - sentiment_rank) / max(sentiment_universe - 1, 1) * 100),
        )
        if sentiment_is_fresh
        and sentiment_rank is not None
        and sentiment_universe is not None
        and 1 <= sentiment_rank <= sentiment_universe
        else None
    )


def _parse_lhb_count(snapshot: _Snapshot | None) -> float | None:
    if snapshot is None:
        return None
    lhb = snapshot.facts
    lhb_statistics = _parse_observations(lhb.get("lhb_statistics"))
    lhb_count_values = [
        value
        for row in lhb_statistics
        if (value := read_quote_metric(row, ("lhb_count_30d", "上榜次数", "count"))) is not None
    ]
    if lhb_count_values:
        return max(lhb_count_values)
    if lhb_statistics:
        snapshot_day = parse_digit_date(snapshot.row.get("snapshot_date")) or date.today()
        parsed_dates = [
            row_date
            for row in lhb_statistics
            if (
                row_date := parse_digit_date(
                    row.get("trade_date") or row.get("上榜日期") or row.get("日期")
                )
            )
        ]
        return float(
            sum(0 <= (snapshot_day - row_date).days <= 30 for row_date in parsed_dates)
            if parsed_dates
            else len(lhb_statistics)
        )
    if (
        snapshot.row.get("degraded")
        or str(lhb.get("availability") or "available") != "available"
        or "lhb_statistics" not in lhb
    ):
        return None
    latest_lhb_day = parse_digit_date(lhb.get("latest_lhb_date"))
    snapshot_day = parse_digit_date(snapshot.row.get("snapshot_date")) or date.today()
    return 1.0 if latest_lhb_day and 0 <= (snapshot_day - latest_lhb_day).days <= 30 else 0.0


class _Events(NamedTuple):
    titles: list[str]
    title_count: int | None
    positive: bool | None


def _parse_events(events: Mapping[str, object], notices: Mapping[str, object]) -> _Events:
    rows = _parse_observations(events.get("event_notices"))
    rows.extend(_parse_observations(notices.get("recent_notices")))
    if not rows:
        return _Events([], None, None)
    titles = list(dict.fromkeys(_parse_report_text(rows, "公告标题", "标题", "title")))
    positive_catalyst_keywords = (
        "预告",
        "增长",
        "大订单",
        "中标",
        "新品",
        "合作",
        "并购",
        "增持",
        "回购",
    )
    positive = any(keyword in title for title in titles for keyword in positive_catalyst_keywords)
    return _Events(titles, len(titles), positive)


def _main_fund_flow(capital: dict[str, object], snapshot_date: object) -> float | None:
    from research_system.adapters.vendors.main_fund_flow import (
        AMOUNT,
        normalize_main_fund_flow,
    )

    view = normalize_main_fund_flow(capital, as_of_date=snapshot_date)
    rows = view.get("recent_flows", ())
    amounts: list[float] = [row[AMOUNT] / 100_000_000 for row in rows[:5]]
    return sum(amounts) if amounts else None


class _SymbolFeatures:
    def __init__(self, snapshots: _SymbolSnapshots) -> None:
        self.snapshots = snapshots
        symbol = snapshots.symbol
        name, self.data_period = snapshots.identity()
        market = snapshots.facts("market")
        fundamental = snapshots.facts("fundamental")
        fields = FinancialFields(market, fundamental, snapshots.facts("valuation"))
        self.metrics = FinancialFeatures(fields)
        self.research = _Research(snapshots.facts("research"), name, symbol, self.metrics.eps.value)
        self.name = self.research.name
        self.industry_facts = snapshots.facts("industry")
        self.industry = self.research.parse_industry(self.industry_facts, fields.info)
        self.sentiment_heat = _parse_sentiment_heat(
            snapshots.facts("sentiment"), snapshots.snapshot_date("sentiment")
        )
        self.lhb_count = _parse_lhb_count(snapshots.grouped.get("lhb"))
        self.events = _parse_events(snapshots.facts("events"), snapshots.facts("notice"))
        self.main_flow = _main_fund_flow(
            snapshots.facts("capital_flow"), snapshots.snapshot_date("capital_flow")
        )
        self.technical_values, self.technical_sources, self.technical_derivations = (
            derive_kline_features(snapshots.facts("kline"), symbol=symbol, name=self.name)
        )
        # Product holdings do not count as named fund managers.
        managers = snapshots.facts("fund_holders").get("fund_managers")
        self.manager_count = float(len(managers)) if isinstance(managers, list) else None
        self._parse_market(market, fundamental, fields.info)
        self._parse_chain(snapshots.facts("lhb"), snapshots.facts("chain"))

    def _parse_market(
        self,
        market_facts: Mapping[str, object],
        fundamental_facts: Mapping[str, object],
        info: Mapping[str, object],
    ) -> None:
        market_route = MarketRouter().classify(symbol=self.snapshots.symbol, query=self.name)
        self.market = market_route.market_code or None
        self.country = (
            str(
                market_facts.get("country")
                or fundamental_facts.get("country")
                or market_route.country
                or ""
            )
            .strip()
            .upper()
            or None
        )
        self.currency = (
            str(
                market_facts.get("currency")
                or fundamental_facts.get("currency")
                or info.get("currency")
                or market_route.currency
                or ""
            )
            .strip()
            .upper()
            or None
        )
        self.currency_symbol = _parse_currency_symbol(self.currency, self.market)

    def _parse_chain(self, lhb: dict[str, object], chain_facts: dict[str, object]) -> None:
        youzi = cast(Iterable[object], lhb.get("matched_youzi") or [])
        self.matched_youzi = [str(item) for item in youzi if str(item).strip()]
        market_cap = self.metrics.market_cap
        ai_evidence_text = " ".join(
            (
                self.industry,
                self.name,
                " ".join(self.events.titles),
                json.dumps(chain_facts, ensure_ascii=False, default=str) if chain_facts else "",
            )
        ).lower()
        self.chain_keywords = [
            keyword for keyword in _AI_CHAIN_KEYWORDS if keyword.lower() in ai_evidence_text
        ]
        self.chain_hit = bool(self.chain_keywords) if ai_evidence_text.strip() else None
        self.smallcap = 0 < market_cap < 300 if market_cap is not None else None

    def values(self) -> dict[str, object]:
        return {
            **self.metrics.values(),
            "industry": self.industry or None,
            "research_coverage": self.research.coverage,
            "buy_rating_pct": self.research.buy_rating_pct,
            "consensus_growth_to_2026": self.research.consensus_growth,
            "sentiment_heat": self.sentiment_heat,
            "lhb_30d_count": self.lhb_count,
            "recent_events_count": self.events.title_count,
            "has_positive_catalyst": self.events.positive,
            "main_fund_5d_net_yi": self.main_flow,
            "fund_manager_count": self.manager_count,
            "roe_5y_min": self.metrics.history.roe_5y_min,
            "roe_5y_above_15": self.metrics.history.roe_5y_above_15,
            "consecutive_profit_years": self.metrics.history.consecutive_profit_years,
            "pe_quantile_5y": self.metrics.history.pe_quantile_5y,
            "market": self.market,
            "country": self.country,
            "currency": self.currency,
            "currency_symbol": self.currency_symbol or None,
            "matched_youzi": self.matched_youzi,
            "ai_chain_hit": self.chain_hit,
            "ai_chain_keywords": self.chain_keywords if self.chain_hit is not None else None,
            "ai_smallcap": self.smallcap,
            # Latest UZI marks source-less sole-dependency features as explicit
            # missing values so affected rules are skipped rather than failed.
            "founder_active": None,
            "founder_ownership_pct": None,
            "ev_to_revenue": None,
            "governance_score": None,
            "insider_selling_recent": None,
            "retail_holding_pct": None,
            "ceo_promotional_score": None,
            "audit_qualified": None,
            "off_balance_debt_ratio": None,
            "capex_growth_yoy": None,
            "btc_holdings_b": None,
            **self.technical_values,
        }

    def sources(self) -> dict[str, str]:
        field_sources = self.metrics.sources(self.snapshots.parse_market_source())
        field_sources.update(self.technical_sources)
        field_sources.update(
            {
                key: source
                for key, source in {
                    "industry": "industry_snapshot"
                    if self.industry_facts.get("industry")
                    else "research_snapshot"
                    if self.research.reports
                    else None,
                    "research_coverage": "research_snapshot.reports" if self.research.reports else None,
                    "buy_rating_pct": "research_snapshot.reports"
                    if self.research.buy_rating_pct is not None
                    else None,
                    "consensus_growth_to_2026": "research_snapshot.reports+fundamental_snapshot"
                    if self.research.consensus_growth is not None
                    else None,
                    "sentiment_heat": "sentiment_snapshot.hot_rank_latest"
                    if self.sentiment_heat is not None
                    else None,
                    "lhb_30d_count": "lhb_snapshot.lhb_statistics"
                    if self.lhb_count is not None
                    else None,
                    "recent_events_count": "events_snapshot+notice_snapshot"
                    if self.events.title_count is not None
                    else None,
                    "has_positive_catalyst": "events_snapshot+notice_snapshot"
                    if self.events.positive is not None
                    else None,
                    "main_fund_5d_net_yi": "capital_flow_snapshot.recent_flows"
                    if self.main_flow is not None
                    else None,
                    "fund_manager_count": "fund_holders_snapshot.holders"
                    if self.manager_count is not None
                    else None,
                    "market": "symbol_identity" if self.market else None,
                    "country": "symbol_identity" if self.market else None,
                    "currency": "market_snapshot+fundamental_snapshot+symbol_identity"
                    if self.currency
                    else None,
                    "currency_symbol": "currency_mapping" if self.currency_symbol else None,
                    "revenue_b": self.metrics.revenue.source,
                    "rev": self.metrics.revenue.source,
                    "ai_chain_hit": "industry_snapshot+chain_snapshot+events_snapshot"
                    if self.chain_hit is not None
                    else None,
                    "ai_chain_keywords": "industry_snapshot+chain_snapshot+events_snapshot"
                    if self.chain_hit is not None
                    else None,
                    "ai_smallcap": "market_snapshot" if self.smallcap is not None else None,
                }.items()
                if source
            }
        )
        return field_sources

    def derivations(self) -> list[str]:
        derivations = self.technical_derivations.copy()
        if self.sentiment_heat is not None:
            derivations.append("sentiment_heat=current_rank_percentile_within_market_universe")
        derivations.extend(self.metrics.derivations())
        if self.chain_hit is not None:
            derivations.append(
                "ai_chain_hit=keyword_matches_in_verified_industry_chain_and_event_evidence"
            )
        return derivations

    def report(self) -> dict[str, object]:
        values = self.values()
        field_sources = self.sources()
        sector = self.snapshots.facts("sector")
        return {
            "symbol": self.snapshots.symbol,
            "ticker": self.snapshots.symbol,
            "name": self.name,
            "data_period": self.data_period,
            **values,
            "pct_change": self.metrics.pct_change,
            "amount": self.metrics.amount,
            "notice_count": read_quote_metric(
                self.snapshots.facts("notice"), ("notice_count", "disclosures_count")
            ),
            "capital_flow": self.snapshots.facts("capital_flow"),
            "sentiment": self.snapshots.facts("sentiment"),
            "segments": self.metrics.segments,
            "field_sources": field_sources,
            "feature_derivations": self.derivations(),
            "assumptions": self.metrics.assumptions(),
            "data_gap": [key for key, value in values.items() if value is None],
            "sector": str(sector.get("sector") or sector.get("name") or self.industry or ""),
            "available_fields": [key for key, value in values.items() if value is not None],
        }


def build_features(snapshot_rows: Sequence[object], symbol: str) -> dict[str, object]:
    return _SymbolFeatures(_SymbolSnapshots(snapshot_rows, symbol)).report()


UZI_QUICK_SCAN_INVESTOR_IDS: tuple[str, ...] = (
    "buffett",
    "duan",
    "lynch",
    "oneill",
    "wood",
    "marks",
    "minervini",
    "zhang_mz",
    "zhao_lg",
    "chen_xq",
)
UZI_QUICK_SCAN_DIMENSIONS: tuple[str, ...] = (
    "1_financials",
    "2_kline",
    "10_valuation",
    "18_trap",
)


def _parse_scan_dimension(
    snapshot: _Snapshot | None,
) -> tuple[dict[str, object], str]:
    if snapshot is None:
        return {}, "data_gap"
    row, facts = snapshot
    raw = facts.get("_uzi_raw_result")
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        data = {
            key: value
            for key, value in facts.items()
            if not str(key).startswith("_key")
            and not str(key).startswith("_uzi_")
            and key not in {"availability", "market_overview", "financial_abstract", "history"}
        }
    quality = str(row.get("quality_status") or facts.get("availability") or "").strip().lower()
    if not data or quality == "data_gap":
        return {}, "data_gap"
    return dict(data), quality or "available"


def build_quick_scan(snapshot_rows: list[dict[str, object]], symbols: list[str]) -> dict[str, object]:
    """Evaluate the four quick-scan dimensions with the ten UZI 3.9.4 seats."""
    symbol = str((symbols or [""])[0] or "").strip()
    snapshots = _SymbolSnapshots(snapshot_rows, symbol)
    dimensions = {
        key: _parse_scan_dimension(snapshots.grouped.get(kind))
        for key, kind in zip(
            UZI_QUICK_SCAN_DIMENSIONS, ("fundamental", "kline", "valuation", "trap"), strict=True
        )
    }
    dimension_status = {key: status for key, (_, status) in dimensions.items()}
    features = _SymbolFeatures(snapshots).report() if symbol else {}
    trap_data, trap_status = dimensions["18_trap"]
    trap_level = str(trap_data.get("trap_level") or "").strip() or None
    # Upstream stock_features defaults an absent trap payload to safe.  The
    # product policy is stricter: only a real dimension-18 observation can
    # establish safety.
    features["trap_level"] = trap_level
    features["is_safe"] = ("安全" in trap_level) if trap_level else None

    seats_by_id = {str(row["id"]): row for row in PANEL_REGISTRY}
    votes = [
        _registered_panel_vote(symbol, seats_by_id[investor_id], features)
        for investor_id in UZI_QUICK_SCAN_INVESTOR_IDS
    ]
    result = summarize_votes(votes)
    missing_dimensions = [key for key, status in dimension_status.items() if status == "data_gap"]
    risks = parse_scan_risks(trap_data, missing_dimensions)
    markdown = render_scan(symbol, result, votes, trap_level, risks)
    available_count = sum(status != "data_gap" for status in dimension_status.values())
    quality_status = (
        "available"
        if available_count == len(UZI_QUICK_SCAN_DIMENSIONS) and result.score is not None
        else "degraded"
        if available_count
        else "data_gap"
    )
    return {
        "command": "quick-scan",
        "methodology_version": UZI_METHOD_VERSION,
        "source_commit": UZI_SOURCE_COMMIT,
        "symbol": symbol or None,
        "required_dimensions": list(UZI_QUICK_SCAN_DIMENSIONS),
        "dimension_status": dimension_status,
        "investor_ids": list(UZI_QUICK_SCAN_INVESTOR_IDS),
        "verdict": result.verdict,
        "aggregate_score": result.score,
        "votes": votes,
        "trap_level": trap_level,
        "trap_signals_hit": trap_data.get("signals_hit_count"),
        "risks": risks,
        "markdown": markdown,
        "output_format": "markdown",
        "html_generated": False,
        "quality_status": quality_status,
        "confidence": result.confidence,
        "data_gap": missing_dimensions,
        "risk_flags": [
            "decision_support_only",
            *(("trap_status_unknown",) if trap_status == "data_gap" else ()),
        ],
    }


_PANEL_FIELD_FEATURES: dict[str, tuple[str, ...]] = {
    "1_financials": (
        "revenue_latest_yi",
        "net_profit_latest_yi",
        "operating_cash_flow_yi",
        "roe",
        "net_margin",
    ),
    "2_kline": ("stage_num", "ma_bull_aligned", "rsi", "volatility_1y"),
    "3_macro": ("macro_rate_cycle", "macro_rate_easing"),
    "4_peers": ("vs_peer_avg_pe", "industry_rank"),
    "5_chain": ("ai_chain_hit", "ai_chain_keywords"),
    "7_industry": ("industry", "industry_growth", "industry_lifecycle"),
    "9_futures": ("macro_commodity",),
    "10_valuation": ("pe", "pb", "market_cap_yi"),
    "11_governance": ("governance_score", "no_violations", "has_pledge_issue"),
    "12_capital_flow": ("main_fund_5d_net_yi",),
    "13_policy": ("policy_supportive",),
    "14_moat": ("moat_total", "moat_intangible", "moat_network", "moat_scale"),
    "15_events": ("recent_events_count", "has_positive_catalyst"),
    "16_lhb": ("lhb_30d_count",),
    "17_sentiment": ("sentiment_heat",),
    "18_trap": ("is_safe",),
}


def _registered_panel_vote(
    symbol: str, investor: dict[str, object], features: dict[str, object]
) -> ScanVote:
    investor_id = str(investor["id"])
    fields = list(cast(list[str], investor["fields"]))
    checks: list[dict[str, object]] = []
    for field in fields:
        feature_names = _PANEL_FIELD_FEATURES.get(field, ())
        present = any(features.get(name) is not None for name in feature_names)
        checks.append(
            {
                "dimension": field,
                "status": "available" if present else "data_gap",
                "feature_names": list(feature_names),
            }
        )
    # Preserve None so the rule engine distinguishes unobserved fields from failed rules.
    rule_result = evaluate_investor(investor_id, features)
    score = float(rule_result["score"])
    uzi_confidence = float(rule_result["confidence"])
    confidence = max(0.0, min(1.0, uzi_confidence / 100.0))
    return {
        "symbol": symbol,
        "investor_id": investor_id,
        "perspective_id": investor_id,
        "perspective_label": str(investor["name"]),
        "investor_name_en": investor.get("en"),
        "methodology_source": investor.get("source"),
        "avatar_seed": investor.get("avatar_seed"),
        "tier": investor.get("tier"),
        "school": str(investor["group"]),
        "required_dimensions": fields,
        "signal": str(rule_result["signal"]),
        "score": score,
        "confidence": confidence,
        "uzi_confidence": uzi_confidence,
        "reasoning": str(rule_result["rationale"]),
        "headline": str(rule_result["headline"]),
        "pass_rules": list(rule_result["pass_rules"]),
        "fail_rules": list(rule_result["fail_rules"]),
        "pass_count": int(rule_result["pass_count"]),
        "fail_count": int(rule_result["fail_count"]),
        "skipped_rule_count": int(rule_result.get("skipped_rule_count", 0)),
        "weight_pass": int(rule_result["weight_pass"]),
        "weight_total": int(rule_result["weight_total"]),
        "rule_engine_version": str(rule_result["rule_engine_version"]),
        "skip_reason": rule_result.get("skip_reason"),
        "time_horizon": rule_result.get("time_horizon"),
        "position_sizing": rule_result.get("position_sizing"),
        "what_would_change_my_mind": rule_result.get("what_would_change_my_mind"),
        "checks": checks,
        "is_methodology_perspective": True,
        "is_real_person_advice": False,
        "rule_mode": "uzi_3_9_2_source_parity",
    }


__all__ = [
    "UZI_METHOD_VERSION",
    "UZI_SOURCE_COMMIT",
    "build_features",
    "build_quick_scan",
    "select_profile",
    "UZI_QUICK_SCAN_DIMENSIONS",
    "UZI_QUICK_SCAN_INVESTOR_IDS",
]
