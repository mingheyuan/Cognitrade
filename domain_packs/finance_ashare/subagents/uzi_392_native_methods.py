"""Pinned UZI 3.9.4 pure-method execution inside the Finance DomainPack.

The upstream functions are called without rewriting their formulas.  Agent OS
adds only the outer result envelope, source lineage, call-shape validation and
missing-data/default disclosure.  Pinned optional defaults still execute, but
the envelope marks their evidence quality as degraded.
"""

from __future__ import annotations

import importlib
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, cast

from domain_packs.finance_ashare.subagents.uzi_bonus_inputs import (
    select_bonus_inputs,
    uses_owned_bonus_inputs,
    uses_skill_bonus_inputs,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
    Uzi392FetcherRuntime,
)
from research_system.common.records import iter_records, parse_optional_record
from research_system.runtime.event_store import record_runtime_failure

UZI_NATIVE_METHOD_IDS: tuple[str, ...] = (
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
    "quantitative_screen",
    "sector_review",
    "ic_memo",
    "porter_bcg",
    "dd_checklist",
    "unit_economics",
    "value_creation_plan",
    "portfolio_rebalance",
    "ai_readiness",
    "earnings_preview",
    "model_update",
    "returns_attribution",
    "holding_rebalance",
)

_FETCHER_BY_SNAPSHOT_TYPE = {
    "market": "0_basic",
    "fundamental": "1_financials",
    "kline": "2_kline",
    "macro": "3_macro",
    "peers": "4_peers",
    "chain": "5_chain",
    "research": "6_research",
    "industry": "7_industry",
    "materials": "8_materials",
    "futures": "9_futures",
    "valuation": "10_valuation",
    "governance": "11_governance",
    "capital_flow": "12_capital_flow",
    "policy": "13_policy",
    "moat": "14_moat",
    "events": "15_events",
    "lhb": "16_lhb",
    "sentiment": "17_sentiment",
    "trap": "18_trap",
    "contests": "19_contests",
    # UZI 3.9.4's pipeline registry stores the fund-holder fetcher under
    # ``6_fund_holders`` and spills ``fund_managers`` to raw_data's top level.
    "fund_holders": "6_fund_holders",
    "similar_stocks": "similar_stocks",
}

_REQUIRED_DIMENSIONS: dict[str, tuple[str, ...]] = {
    "dcf": ("0_basic", "1_financials"),
    # ``similar_stocks`` is a raw_data top-level bonus collector in UZI's
    # pipeline, not a numbered dimension.  An empty peer set is valid input to
    # the native comps function, so it must not be treated as a missing
    # dimension here.
    "comps": ("0_basic", "1_financials"),
    "three_statement": ("1_financials",),
    "quick_lbo": ("1_financials",),
    "accretion_dilution": ("0_basic", "1_financials"),
    "initiation_report": ("0_basic", "1_financials", "14_moat"),
    "earnings_review": ("1_financials",),
    "catalyst_calendar": ("15_events",),
    "thesis_tracker": ("1_financials", "2_kline"),
    "morning_note": ("0_basic", "2_kline", "12_capital_flow", "16_lhb", "17_sentiment"),
    "quantitative_screen": (),
    "sector_review": ("4_peers", "5_chain", "7_industry"),
    "ic_memo": ("0_basic", "1_financials", "14_moat"),
    "porter_bcg": ("0_basic", "7_industry", "14_moat"),
    "dd_checklist": ("1_financials",),
    "unit_economics": ("0_basic", "1_financials"),
    "value_creation_plan": ("0_basic", "1_financials", "7_industry"),
    "ai_readiness": (
        "0_basic",
        "1_financials",
        "5_chain",
        "7_industry",
        "11_governance",
        "13_policy",
        "14_moat",
        "15_events",
        "17_sentiment",
        "18_trap",
    ),
    "earnings_preview": ("0_basic", "1_financials"),
    "model_update": ("0_basic", "1_financials"),
}


class _Ticker(Protocol):
    full: str
    code: str
    market: str


class _MarketRouter(Protocol):
    def parse_ticker(self, raw: str) -> _Ticker: ...


_NON_NATIVE_FIELDS = {
    "availability",
    "data_gap",
    "message",
    "degrade_reason",
    "browser_evidence",
    "fallback_search_results",
    "fund_managers",
    "similar_stocks",
    # These are ArtifactBoard display aliases derived from
    # the same native payload.  They must never be recovered
    # back into UZI's original dimension envelope.
    "market_overview",
    "financial_abstract",
    "history",
}


def _snapshot_scoring_exclusion(row: Mapping[str, object]) -> tuple[bool, dict[str, object]]:
    """Read the persisted, audit-backed scoring policy from a frozen row."""
    scoring_policy = _parse_observations(row.get("scoring_policy"))
    query_manifest = _parse_observations(row.get("query_manifest"))
    degradation = dict(_parse_observations(query_manifest.get("degradation")))
    excluded = bool(
        scoring_policy.get("excluded") is True or degradation.get("excluded_from_scoring") is True
    )
    if excluded and not degradation:
        degradation = {
            "excluded_from_scoring": True,
            "reason_code": scoring_policy.get("reason_code"),
            "message": scoring_policy.get("reason"),
        }
    return excluded, degradation


def _parse_source_trace(row: Mapping[str, object], facts: Mapping[str, object]) -> list[object]:
    trace = row.get("source_trace") or facts.get("_uzi_source_trace") or row.get("source_refs") or []
    return list(cast(Iterable[object], trace))


def _parse_native_data(
    row: Mapping[str, object],
    facts: Mapping[str, object],
    result: dict[str, object],
) -> dict[str, object]:
    data = dict(cast(Mapping[str, object], result.get("data") or {}))
    # Recovery fills missing observations without replacing the native fetcher's values.
    candidates = {
        str(key): value
        for key, value in facts.items()
        if not str(key).startswith("_") and key not in _NON_NATIVE_FIELDS
    }
    recovered = []
    for key, value in candidates.items():
        if _missing_native_value(data.get(key)) and not _missing_native_value(value):
            data[key] = value
            recovered.append(key)
    result["data"] = data
    if recovered:
        result["recovery"] = {
            "field_policy": "fill_missing_only",
            "fields": recovered,
            "source_trace": _parse_source_trace(row, facts),
        }
    return data


def _copy_transport_fields(
    source: Mapping[str, object],
    keys: tuple[str, ...],
    target: dict[str, object],
) -> None:
    # The first explicit value wins, even when that value is null or an empty list.
    for key in keys:
        field = source.get(key)
        if isinstance(field, dict) and field.get("present") is True and key not in target:
            target[key] = field.get("value")


class _RawDimensions:
    def __init__(self) -> None:
        self.dimensions: dict[str, dict[str, object]] = {}
        self.root_fields: dict[str, object] = {}
        self.has_root_transport = False
        self.top_level_fields: dict[str, object] = {}
        self.scoped_rows: list[Mapping[str, object]] = []

    def add(self, fetcher_id: str, row: Mapping[str, object]) -> None:
        self.scoped_rows.append(row)
        excluded, degradation = _snapshot_scoring_exclusion(row)
        facts = _parse_native_fields(row.get("facts"))
        root = _parse_native_fields(facts.get("_uzi_root_fields"))
        if root:
            self.has_root_transport = True
        _copy_transport_fields(
            root, ("ticker", "market", "code", "full", "fetched_at"), self.root_fields
        )
        _copy_transport_fields(
            _parse_native_fields(facts.get("_uzi_top_level_fields")),
            ("fund_managers", "similar_stocks"),
            self.top_level_fields,
        )

        raw = facts.get("_uzi_raw_result")
        if isinstance(raw, dict):
            native_result = dict(raw)
            if excluded:
                native_result["_excluded_from_scoring"] = True
                native_result["_degradation"] = degradation
            data = _parse_native_data(row, facts, native_result)
            limits = _parse_native_fields(facts.get("_uzi_transport_limitations"))
            self._extract_bonus(
                fetcher_id, raw.get("data"), data, limits.get("bonus_status") == "not_fixed_historical"
            )
            if fetcher_id != "similar_stocks":
                self.dimensions[fetcher_id] = native_result
        elif excluded and fetcher_id != "similar_stocks":
            self.dimensions[fetcher_id] = {
                "data": {},
                "error": str(degradation.get("reason_code") or "historical_unavailable_disclosure"),
                "_excluded_from_scoring": True,
                "_degradation": degradation,
            }

    def _extract_bonus(
        self, fetcher_id: str, original: object, data: dict[str, object], unsafe: bool
    ) -> None:
        if fetcher_id == "6_fund_holders":
            managers = data.pop("fund_managers", None)
            if (
                "fund_managers" not in self.top_level_fields
                and not unsafe
                and isinstance(original, dict)
                and "fund_managers" in original
            ):
                self.top_level_fields["fund_managers"] = managers
        elif (
            fetcher_id == "similar_stocks"
            and "similar_stocks" not in self.top_level_fields
            and not unsafe
            and "similar_stocks" in data
        ):
            self.top_level_fields["similar_stocks"] = data["similar_stocks"]

    def _legacy_root(self, symbol: str, target: _Ticker, router: _MarketRouter) -> dict[str, object]:
        # On-demand snapshots may predate the root transport fields.
        basic = self.dimensions.get("0_basic")
        market = basic.get("market") if basic is not None else None
        ticker = basic.get("ticker") if basic is not None else None
        resolved_ticker = str(ticker or symbol).strip() or symbol
        try:
            info = router.parse_ticker(resolved_ticker)
        except (TypeError, ValueError):
            info = target
        return {
            "ticker": resolved_ticker,
            "market": market if market in {"A", "H", "U"} else info.market,
            "code": info.code,
            "full": info.full,
        }

    def assemble(self, symbol: str, target: _Ticker, router: _MarketRouter) -> dict[str, object]:
        bonus = self.top_level_fields
        if uses_owned_bonus_inputs(self.scoped_rows):
            bonus = {
                key: decision["value"]
                for key, decision in select_bonus_inputs(self.scoped_rows).items()
                if decision["present"]
            }
        root = (
            self.root_fields if self.has_root_transport else self._legacy_root(symbol, target, router)
        )
        raw: dict[str, object] = {**root, "dimensions": self.dimensions, **bonus}
        if uses_skill_bonus_inputs(self.scoped_rows):
            # Wave 3 has only the top-level bonus and retains no pipeline code/full aliases.
            self.dimensions.pop("6_fund_holders", None)
            raw.pop("code", None)
            raw.pop("full", None)
        return raw


def build_uzi_raw(snapshot_rows: Sequence[object], symbol: str) -> dict[str, object]:
    _initialize_native_imports()
    router = cast(_MarketRouter, importlib.import_module("lib.market_router"))
    target = router.parse_ticker(symbol)
    assembly = _RawDimensions()
    for row in iter_records(snapshot_rows):
        row_symbol = str(row.get("symbol") or "").strip()
        if not row_symbol:
            continue
        try:
            row_target = router.parse_ticker(row_symbol).full
        except (TypeError, ValueError):
            row_target = row_symbol
        if row_target == target.full:
            kind = str(row.get("snapshot_type") or "").strip()
            fetcher_id = _FETCHER_BY_SNAPSHOT_TYPE.get(kind)
            if fetcher_id:
                assembly.add(fetcher_id, row)
    return assembly.assemble(symbol, target, router)


def _missing_native_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in {"", "—", "-", "N/A", "None"}
    return isinstance(value, (list, dict)) and not value


def _missing_positive_observation(value: object) -> bool:
    if isinstance(value, bool) or _missing_native_value(value):
        return True
    try:
        number = float(cast(float | str, value))
    except (TypeError, ValueError):
        # Native placeholders are not observations of a positive amount.
        missing = True
    else:
        missing = not math.isfinite(number) or number <= 0
    return missing


def _has_numeric_observation(value: object) -> bool:
    if isinstance(value, bool) or _missing_native_value(value):
        return False
    try:
        number = float(str(value).replace("%", "").replace(",", "").strip())
    except (TypeError, ValueError):
        # Malformed observations do not count toward the history requirement.
        numeric = False
    else:
        numeric = math.isfinite(number)
    return numeric


def _numeric_observation_count(value: object) -> int:
    observations = value if isinstance(value, list) else ()
    return sum(1 for item in observations if _has_numeric_observation(item))


_SCREEN_REQUIRED_DIMENSIONS: dict[str, tuple[str, ...]] = {
    "value": ("1_financials",),
    "growth": ("1_financials",),
    "quality": ("1_financials", "14_moat"),
    "gulp": ("1_financials", "2_kline"),
    "short": ("1_financials",),
}


def _parse_observations(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _parse_native_fields(value: object) -> Mapping[str, object]:
    # Several native methods only read concrete dict payloads, unlike generic screens.
    return value if isinstance(value, dict) else {}


class _MethodEvidence:
    def __init__(self, dimensions: Mapping[str, object]) -> None:
        self.dimensions = dimensions
        self.basic = self.native_data("0_basic")
        self.valuation = self.native_data("10_valuation")

    def _payload(self, dimension: str) -> object:
        row = self.dimensions.get(dimension)
        return row.get("data") if isinstance(row, Mapping) else None

    def native_data(self, dimension: str) -> Mapping[str, object]:
        return _parse_native_fields(self._payload(dimension))

    def observations(self, dimension: str) -> Mapping[str, object]:
        return _parse_observations(self._payload(dimension))

    def valuation_gaps(
        self, method_id: str, assumptions: Mapping[str, object], style: str | None
    ) -> list[str]:
        gaps: list[str] = []
        needs_pe = (
            method_id in {"comps", "thesis_tracker", "morning_note"}
            or method_id == "model_update"
            and "target_pe" in assumptions
            or style in {"value", "gulp", "short"}
        )
        if needs_pe and _missing_positive_observation(self.basic.get("pe_ttm")):
            if _missing_positive_observation(self.valuation.get("pe")):
                gaps.append("observation_missing:pe")
            elif method_id == "morning_note":
                gaps.append("native_source_limitation:morning_note.basic_pe_display")
        if (
            style == "value"
            and _missing_positive_observation(self.basic.get("pb"))
            and _missing_positive_observation(self.valuation.get("pb"))
        ):
            gaps.append("observation_missing:pb")
        return gaps

    def screen_gaps(self, style: str) -> list[str]:
        gaps: list[str] = []
        financial_data = self.observations("1_financials")
        health = _parse_observations(financial_data.get("financial_health"))
        if style in {"growth", "gulp", "short"}:
            gaps.extend(_growth_history_gaps(financial_data))
        if style == "growth":
            if not _numeric_observation_count(financial_data.get("net_profit_history")):
                gaps.append("observation_missing:1_financials.net_profit_history")
            gaps.append("native_source_limitation:gross_margin_expanding_unimplemented")
        if style in {"value", "quality"}:
            if not _has_numeric_observation(financial_data.get("operating_cash_flow_yi")):
                gaps.append("observation_missing:1_financials.operating_cash_flow_yi")
            if not _has_numeric_observation(health.get("debt_ratio")):
                gaps.append("observation_missing:1_financials.financial_health.debt_ratio")
        if style == "value" and (
            not _has_numeric_observation(self.basic.get("dividend_yield_ttm"))
            and not _has_numeric_observation(self.valuation.get("dividend_yield"))
        ):
            gaps.append("observation_missing:dividend_yield")
        if style == "quality":
            gaps.extend(self._quality_screen_gaps(financial_data))
        if style == "gulp":
            kline_data = self.observations("2_kline")
            if _missing_native_value(kline_data.get("stage")):
                gaps.append("observation_missing:2_kline.stage")
        if style == "short" and not _has_numeric_observation(health.get("debt_ratio")):
            gaps.append("observation_missing:1_financials.financial_health.debt_ratio")
        return gaps

    def _quality_screen_gaps(self, financial_data: Mapping[str, object]) -> list[str]:
        gaps: list[str] = []
        moat_scores = _parse_observations(self.observations("14_moat").get("scores"))
        if _numeric_observation_count(financial_data.get("roe_history")) < 5:
            gaps.append("observation_missing:1_financials.roe_history_5y")
        if not _numeric_observation_count(
            financial_data.get("revenue_history")
        ) or not _numeric_observation_count(financial_data.get("net_profit_history")):
            gaps.append("observation_missing:1_financials.net_margin_inputs")
        for key in ("intangible", "switching", "network", "scale"):
            if not _has_numeric_observation(moat_scores.get(key)):
                gaps.append(f"observation_missing:14_moat.scores.{key}")
        return gaps

    def ai_readiness_gaps(self) -> list[str]:
        gaps: list[str] = []
        financial_data = self.observations("1_financials")
        if _missing_positive_observation(
            self.basic.get("market_cap_yi") or self.basic.get("market_cap")
        ):
            gaps.append("observation_missing:0_basic.market_cap")
        if _missing_native_value(self.basic.get("industry")) and _missing_native_value(
            self.basic.get("name")
        ):
            gaps.append("observation_missing:0_basic.company_identity")
        if not _numeric_observation_count(
            financial_data.get("revenue_history")
        ) or not _numeric_observation_count(financial_data.get("net_profit_history")):
            gaps.append("observation_missing:1_financials.margin_inputs")
        required_observations = {
            "5_chain": ("upstream", "main_business_breakdown", "downstream"),
            "7_industry": ("industry", "industry_overview", "growth"),
            "11_governance": ("pledge", "insider_trades_1y"),
            "13_policy": ("policy_dir", "snippets"),
            "14_moat": ("scores",),
            "15_events": ("event_timeline", "recent_news", "recent_notices"),
            "17_sentiment": ("thermometer_value", "sentiment_label"),
            "18_trap": ("trap_level", "signals"),
        }
        for dimension, keys in required_observations.items():
            data = self.observations(dimension)
            if dimension in {"11_governance", "15_events", "18_trap"}:
                available = any(key in data for key in keys)
            elif dimension == "14_moat":
                scores = _parse_observations(data.get("scores"))
                available = any(_has_numeric_observation(value) for value in scores.values())
            else:
                available = any(not _missing_native_value(data.get(key)) for key in keys)
            if not available:
                gaps.append(f"observation_missing:{dimension}.semantic_fields")
        return gaps

    def forecast_gaps(self, method_id: str, assumptions: Mapping[str, object]) -> list[str]:
        gaps: list[str] = []
        if method_id in {"dcf", "initiation_report", "ic_memo", "model_update"}:
            financial = self.native_data("1_financials")
            if _missing_positive_observation(financial.get("operating_cash_flow_yi")):
                gaps.append("native_proxy_used:dcf.fcf_from_net_income")
        if method_id == "earnings_review" and "consensus" not in assumptions:
            research = self.native_data("6_research")
            if _missing_positive_observation(
                research.get("consensus_rev_yi")
            ) or _missing_positive_observation(research.get("consensus_ni_yi")):
                gaps.append("native_fallback_used:earnings_review.consensus")
        if method_id == "earnings_preview":
            if not _dimension_available(self.dimensions.get("6_research")):
                gaps.append("native_fallback_used:earnings_preview.consensus")
            gaps.extend(_earnings_history_gaps(self.native_data("1_financials"), method_id))
        return gaps

    def morning_note_gaps(self) -> list[str]:
        gaps: list[str] = []
        if _missing_positive_observation(self.basic.get("price")):
            gaps.append("observation_missing:0_basic.price")
        kline_data = self.native_data("2_kline")
        if _missing_native_value(kline_data.get("stage")):
            gaps.append("observation_missing:2_kline.stage")
        capital_data = self.native_data("12_capital_flow")
        if _missing_native_value(capital_data.get("main_5d")) and _missing_native_value(
            capital_data.get("main_fund_flow_20d")
        ):
            gaps.append("observation_missing:12_capital_flow.main_flow")
        lhb_data = self.native_data("16_lhb")
        if "lhb_count_30d" not in lhb_data and "events" not in lhb_data:
            gaps.append("observation_missing:16_lhb.activity")
        sentiment_data = self.native_data("17_sentiment")
        if _missing_native_value(sentiment_data.get("thermometer_value")) and _missing_native_value(
            sentiment_data.get("sentiment_label")
        ):
            gaps.append("observation_missing:17_sentiment.heat")
        return gaps

    def sector_gaps(self) -> list[str]:
        gaps: list[str] = []
        industry_data = self.native_data("7_industry")
        if all(
            _missing_native_value(industry_data.get(key))
            for key in ("industry", "tam", "growth", "lifecycle")
        ):
            gaps.append("observation_missing:7_industry.overview")
        peers_data = self.native_data("4_peers")
        if _missing_native_value(peers_data.get("peer_table")) and _missing_native_value(
            peers_data.get("peer_comparison")
        ):
            gaps.append("observation_missing:4_peers.competitive_map")
        chain_data = self.native_data("5_chain")
        if all(
            _missing_native_value(chain_data.get(key))
            for key in ("upstream", "main_business_breakdown", "downstream")
        ):
            gaps.append("observation_missing:5_chain.value_chain")
        return gaps

    def model_update_gaps(self, assumptions: Mapping[str, object]) -> list[str]:
        gaps: list[str] = []
        financial_data = self.native_data("1_financials")
        if (
            "rev_growth" in assumptions
            and _numeric_observation_count(financial_data.get("revenue_history")) < 2
        ):
            gaps.append("observation_missing:model_update.rev_growth_baseline")
        if "gross_margin" in assumptions and _missing_native_value(financial_data.get("gross_margin")):
            gaps.append("observation_missing:model_update.gross_margin_baseline")
        if "net_margin" in assumptions and (
            not _numeric_observation_count(financial_data.get("revenue_history"))
            or not _numeric_observation_count(financial_data.get("net_profit_history"))
        ):
            gaps.append("observation_missing:model_update.net_margin_baseline")
        for key in ("capex_pct", "stage1_growth", "terminal_g", "beta"):
            if key in assumptions:
                gaps.append(f"native_source_limitation:model_update.{key}_baseline")
        return gaps

    def equity_gaps(self) -> list[str]:
        gaps: list[str] = []
        health = _parse_native_fields(self.native_data("1_financials").get("financial_health"))
        has_equity = not _missing_positive_observation(health.get("equity"))
        has_market_cap = not _missing_positive_observation(
            self.basic.get("market_cap_yi") or self.basic.get("market_cap")
        )
        has_pb = not _missing_positive_observation(self.basic.get("pb") or self.valuation.get("pb"))
        if not has_equity and not (has_market_cap and has_pb):
            gaps.append("observation_missing:equity_or_market_cap_and_pb")
        return gaps

    def porter_gaps(self) -> list[str]:
        gaps = ["native_defaults_used:porter_bcg.supplier_buyer_power"]
        scores = _parse_native_fields(self.native_data("14_moat").get("scores"))
        for key in ("intangible", "switching", "scale"):
            if _missing_native_value(scores.get(key)):
                gaps.append(f"observation_missing:14_moat.scores.{key}")
        industry_data = self.native_data("7_industry")
        if _missing_native_value(industry_data.get("growth")):
            gaps.append("observation_missing:7_industry.growth")
        cninfo = _parse_native_fields(industry_data.get("cninfo_metrics"))
        if _missing_native_value(cninfo.get("total_mcap_yi")):
            gaps.append("observation_missing:7_industry.cninfo_metrics.total_mcap_yi")
        return gaps

    def thesis_gaps(self) -> list[str]:
        financial_data = self.native_data("1_financials")
        gaps = _growth_history_gaps(financial_data)
        kline_data = self.native_data("2_kline")
        if _missing_native_value(kline_data.get("stage")):
            gaps.append("observation_missing:2_kline.stage")
        if _missing_native_value(financial_data.get("operating_cash_flow_yi")):
            gaps.append("native_proxy_used:thesis_tracker.fcf")
        return gaps


def _growth_history_gaps(financial_data: Mapping[str, object]) -> list[str]:
    gaps: list[str] = []
    if _numeric_observation_count(financial_data.get("revenue_history")) < 4:
        gaps.append("observation_missing:1_financials.revenue_history_4y")
    if not _numeric_observation_count(financial_data.get("roe_history")):
        gaps.append("observation_missing:1_financials.roe_history")
    return gaps


def _earnings_history_gaps(financial_data: Mapping[str, object], method_id: str) -> list[str]:
    gaps: list[str] = []
    if not _numeric_observation_count(financial_data.get("revenue_history")):
        gaps.append("observation_missing:1_financials.revenue_history")
    if not _numeric_observation_count(financial_data.get("net_profit_history")):
        gaps.append("observation_missing:1_financials.net_profit_history")
    if method_id in {"initiation_report", "ic_memo"} and not _numeric_observation_count(
        financial_data.get("roe_history")
    ):
        gaps.append("observation_missing:1_financials.roe_history")
    return gaps


def _assumption_gaps(method_id: str, assumptions: Mapping[str, object]) -> list[str]:
    gaps: list[str] = []
    if method_id == "catalyst_calendar":
        gaps.append("native_defaults_used:catalyst_calendar.standard_events")

    default_fields = {
        "three_statement": {
            "revenue_growth_y1",
            "revenue_growth_y2",
            "revenue_growth_y3",
            "revenue_growth_y4",
            "revenue_growth_y5",
            "gross_margin",
            "opex_pct_revenue",
            "tax_rate",
            "capex_pct_revenue",
            "dep_pct_revenue",
            "nwc_pct_revenue",
        },
        "quick_lbo": {
            "entry_multiple",
            "debt_multiple",
            "exit_multiple",
            "hold_years",
            "ebitda_growth",
            "interest_rate",
        },
        "accretion_dilution": {
            "premium_pct",
            "cash_pct",
            "synergies_yi",
            "new_debt_rate",
        },
    }
    if method_id in default_fields and not default_fields[method_id].issubset(assumptions):
        gaps.append(f"native_defaults_used:{method_id}")
    if method_id == "model_update" and not assumptions:
        gaps.append("native_defaults_used:model_update.demo_mode")
    if method_id in {"unit_economics", "value_creation_plan"}:
        gaps.append(f"native_defaults_used:{method_id}")
    return gaps


def _method_quality_gaps(
    method_id: str,
    dimensions: Mapping[str, object],
    assumptions: Mapping[str, object],
) -> list[str]:
    required = _REQUIRED_DIMENSIONS.get(method_id, ())
    style = None
    if method_id == "quantitative_screen":
        style = str(assumptions.get("style") or "quality")
        required = _SCREEN_REQUIRED_DIMENSIONS.get(style, ())
    gaps = [
        f"dimension_missing:{dimension}"
        for dimension in required
        if not _dimension_available(dimensions.get(dimension))
    ]
    evidence = _MethodEvidence(dimensions)
    if method_id in {"earnings_review", "initiation_report", "ic_memo"}:
        gaps.extend(_earnings_history_gaps(evidence.observations("1_financials"), method_id))
    gaps.extend(evidence.valuation_gaps(method_id, assumptions, style))
    if style is not None:
        gaps.extend(evidence.screen_gaps(style))
    if method_id == "ai_readiness":
        gaps.extend(evidence.ai_readiness_gaps())
    gaps.extend(evidence.forecast_gaps(method_id, assumptions))
    if method_id == "morning_note":
        gaps.extend(evidence.morning_note_gaps())
    if method_id == "sector_review":
        gaps.extend(evidence.sector_gaps())
    if method_id == "model_update" and assumptions:
        gaps.extend(evidence.model_update_gaps(assumptions))
    if method_id == "three_statement":
        gaps.extend(evidence.equity_gaps())
    if method_id == "porter_bcg":
        gaps.extend(evidence.porter_gaps())
    if method_id == "thesis_tracker":
        gaps.extend(evidence.thesis_gaps())
    gaps.extend(_assumption_gaps(method_id, assumptions))
    return list(dict.fromkeys(gaps))


def _financial_feature_gaps(method_id: str, features: Mapping[str, object]) -> list[str]:
    gaps: list[str] = []
    if method_id in {"dcf", "initiation_report", "ic_memo", "model_update"}:
        price_available = not _missing_positive_observation(features.get("price"))
        shares_available = not _missing_positive_observation(features.get("shares_outstanding_yi"))
        derivable_shares = price_available and not _missing_positive_observation(
            features.get("market_cap_yi")
        )
        if not price_available:
            gaps.append("observation_missing:price")
        if not shares_available and not derivable_shares:
            gaps.append("observation_missing:shares_or_market_cap_and_price")
    if method_id == "accretion_dilution":
        for key in ("price", "shares_outstanding_yi", "eps", "net_profit_latest_yi"):
            value = features.get(key)
            if _missing_native_value(value) or not isinstance(value, (int, float)) or float(value) <= 0:
                gaps.append(f"observation_missing:acquirer.{key}")
    if method_id == "quick_lbo":
        if _missing_positive_observation(features.get("ebitda_yi")):
            if _missing_positive_observation(features.get("revenue_latest_yi")):
                gaps.append("observation_missing:quick_lbo.ebitda_or_revenue")
            else:
                gaps.append("native_proxy_used:quick_lbo.ebitda")
        else:
            gaps.append("native_proxy_used:quick_lbo.ebitda_from_net_income")
    return gaps


def _feature_quality_gaps(
    method_id: str,
    features: Mapping[str, object],
    assumptions: Mapping[str, object],
) -> list[str]:
    gaps = _financial_feature_gaps(method_id, features)
    if method_id == "porter_bcg" and _missing_positive_observation(features.get("market_cap_yi")):
        gaps.append("observation_missing:market_cap_yi")
    if method_id == "value_creation_plan" and not features.get("market_share"):
        gaps.append("observation_missing:market_share")
    if method_id == "model_update" and "target_price" in assumptions and not features.get("price"):
        gaps.append("observation_missing:price")
    style = str(assumptions.get("style") or "quality") if method_id == "quantitative_screen" else None
    if (method_id in {"thesis_tracker", "dd_checklist"} or style in {"growth", "gulp", "short"}) and (
        _missing_native_value(features.get("roe_last"))
        and not _missing_native_value(features.get("roe_latest"))
    ):
        alias = "dd_checklist.roe_last_alias" if method_id == "dd_checklist" else "roe_last_alias"
        gaps.append(f"native_source_limitation:{alias}")
    if (
        style == "growth"
        and _missing_native_value(features.get("eps_growth_3y"))
        and not _missing_native_value(features.get("net_profit_growth_latest"))
    ):
        gaps.append("native_source_limitation:eps_growth_3y_alias")
    return gaps


def _parse_result_gaps(method_id: str, result: Mapping[str, object]) -> list[str]:
    gaps: list[str] = []
    if method_id == "comps":
        if int(cast(str | int, result.get("peer_count") or 0)) < 2:
            gaps.append("observation_missing:comps.peer_count")
        elif not dict(cast(Mapping[str, object], result.get("peer_stats") or {})):
            gaps.append("observation_missing:comps.peer_valuation_metrics")
    if method_id == "earnings_preview" and list(
        cast(Iterable[object], result.get("consensus_notes") or [])
    ):
        gaps.append("native_warning:earnings_preview.consensus_missing")
    if method_id == "model_update":
        for key in ("dcf_impact", "comps_impact"):
            impact = result.get(key)
            if not isinstance(impact, dict) or impact.get("available") is not True:
                gaps.append(f"native_warning:model_update.{key}_unavailable")
    if method_id == "dcf" and str(result.get("net_debt_bridge_note") or "").strip():
        gaps.append("native_source_limitation:dcf.net_debt_bridge_missing")
    return gaps


def _nested_valuation_quality_gaps(
    dcf_result: object,
    comps_result: object,
) -> list[str]:
    gaps: list[str] = []
    if not isinstance(dcf_result, dict) or dcf_result.get("error"):
        gaps.append("native_warning:nested_dcf_unavailable")
    else:
        gaps.extend(_parse_result_gaps("dcf", dcf_result))
    if not isinstance(comps_result, dict) or comps_result.get("error"):
        gaps.append("native_warning:nested_comps_unavailable")
    else:
        gaps.extend(_parse_result_gaps("comps", comps_result))
    return list(dict.fromkeys(gaps))


def _consensus_gaps(consensus: object) -> list[str]:
    gaps: list[str] = []
    record = parse_optional_record(consensus)
    if record is None:
        return ["explicit_assumption_invalid:consensus"]
    for key in ("rev", "ni"):
        value = record.get(key)
        if _missing_native_value(value):
            gaps.append(f"explicit_assumption_missing:consensus.{key}")
        elif (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
        ):
            gaps.append(f"explicit_assumption_invalid:consensus.{key}")
    return gaps


def _hard_input_gaps(method_id: str, assumptions: Mapping[str, object]) -> list[str]:
    gaps: list[str] = []
    if method_id == "earnings_review" and "consensus" in assumptions:
        return _consensus_gaps(assumptions["consensus"])
    if (
        method_id == "thesis_tracker"
        and "direction" in assumptions
        and assumptions.get("direction") not in {"long", "short"}
    ):
        gaps.append("explicit_assumption_invalid:direction")
    if (
        method_id == "quantitative_screen"
        and "style" in assumptions
        and assumptions.get("style") not in {"value", "growth", "quality", "short", "gulp"}
    ):
        gaps.append("explicit_assumption_invalid:style")
    if method_id == "accretion_dilution":
        target = assumptions.get("target")
        if not isinstance(target, dict):
            gaps.append("explicit_assumption_missing:target")
        else:
            gaps.extend(
                f"explicit_assumption_missing:target.{key}"
                for key in (
                    "ticker",
                    "name",
                    "shares_yi",
                    "price",
                    "net_income_yi",
                )
                if _missing_native_value(target.get(key))
            )
            for key in ("shares_yi", "price"):
                value = target.get(key)
                if not _missing_native_value(value) and _missing_positive_observation(value):
                    gaps.append(f"explicit_assumption_invalid:target.{key}")
            net_income = target.get("net_income_yi")
            if not _missing_native_value(net_income) and (
                isinstance(net_income, bool)
                or not isinstance(net_income, (int, float))
                or not math.isfinite(float(net_income))
            ):
                gaps.append("explicit_assumption_invalid:target.net_income_yi")
    return gaps


class _StockRow(TypedDict):
    symbol: str
    result: object
    data_gap: list[str]


def execute_native_method(
    method_id: str,
    snapshot_rows: Sequence[object],
    symbols: list[str],
    inputs: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    if method_id not in UZI_NATIVE_METHOD_IDS:
        raise ValueError(f"Unsupported UZI 3.9.4 native method: {method_id}")
    inputs = dict(inputs) if inputs is not None else {}
    if method_id in {"returns_attribution", "holding_rebalance", "portfolio_rebalance"}:
        return _execute_portfolio_method(method_id, inputs)

    results: list[_StockRow] = []
    completed = 0
    for symbol in symbols:
        row, success = _execute_stock_method(method_id, snapshot_rows, symbol, inputs)
        results.append(row)
        completed += success
    gaps = list(
        dict.fromkeys(
            f"{row['symbol'] or 'unknown'}:{gap}" for row in results for gap in row["data_gap"]
        )
    )
    return {
        "method_id": method_id,
        "source_commit": UZI_SOURCE_COMMIT,
        "implementation": "vendored_uzi_3_9_2_pure_function",
        "results": results,
        "quality_status": "available"
        if results and completed == len(results) and not gaps
        else "degraded"
        if completed
        else "data_gap",
        "data_gap": gaps or ([] if results else ["symbols_missing"]),
        "assumptions": _method_assumptions(inputs, method_id),
    }


class _StockComputation:
    def __init__(
        self, raw: dict[str, object], features: Mapping[str, object], assumptions: dict[str, object]
    ) -> None:
        self.raw = raw
        self.features = features
        self.assumptions = assumptions
        self.fin = importlib.import_module("lib.fin_models")
        self.workflow = importlib.import_module("lib.research_workflow")
        self.deep = importlib.import_module("lib.deep_analysis_methods")

    def calculate(self, method_id: str, quality_gaps: list[str]) -> object:
        if method_id in {"dcf", "comps", "three_statement", "quick_lbo", "accretion_dilution"}:
            return self._financial_model(method_id)
        if method_id in {"initiation_report", "ic_memo", "model_update"}:
            return self._valuation_report(method_id, quality_gaps)
        if method_id in {
            "earnings_review",
            "catalyst_calendar",
            "thesis_tracker",
            "morning_note",
            "quantitative_screen",
            "sector_review",
        }:
            return self._research_workflow(method_id)
        features, raw, deep = self.features, self.raw, self.deep
        if method_id == "porter_bcg":
            return deep.build_competitive_analysis(features, raw)
        if method_id == "dd_checklist":
            return deep.build_dd_checklist(features, raw)
        if method_id == "unit_economics":
            return deep.build_unit_economics(features, raw)
        if method_id == "value_creation_plan":
            return deep.build_value_creation_plan(features, raw)
        if method_id == "ai_readiness":
            return importlib.import_module("lib.tier1.ai_readiness").build_ai_readiness(features, raw)
        if method_id == "earnings_preview":
            return importlib.import_module("lib.tier1.earnings_preview").build_earnings_preview(
                features, raw
            )
        raise AssertionError(method_id)

    def _valuation_report(self, method_id: str, quality_gaps: list[str]) -> object:
        features, raw = self.features, self.raw
        nested_dcf = self.fin.compute_dcf(features)
        nested_comps = self.fin.build_comps_table(features, _parse_peer_features(raw))
        quality_gaps.extend(_nested_valuation_quality_gaps(nested_dcf, nested_comps))
        if method_id == "initiation_report":
            return self.workflow.build_initiating_coverage(features, raw, nested_dcf, nested_comps)
        if method_id == "ic_memo":
            return self.deep.build_ic_memo(features, raw, nested_dcf, nested_comps)
        return importlib.import_module("lib.tier1.model_update").build_model_update(
            features, raw, self.assumptions or None, nested_dcf, nested_comps
        )

    def _financial_model(self, method_id: str) -> object:
        features, assumptions, fin = self.features, self.assumptions, self.fin
        if method_id == "dcf":
            return fin.compute_dcf(features, assumptions or None)
        if method_id == "comps":
            return fin.build_comps_table(features, _parse_peer_features(self.raw))
        if method_id == "three_statement":
            return fin.project_three_stmt(features, assumptions or None)
        if method_id == "quick_lbo":
            return fin.quick_lbo(features, **assumptions)
        deal = dict(assumptions)
        target = dict(cast(Mapping[str, object], deal.pop("target")))
        acquirer = {
            **features,
            "shares_yi": features.get("shares_outstanding_yi"),
            "net_income_yi": features.get("net_profit_latest_yi"),
        }
        return fin.accretion_dilution(acquirer, target, **deal)

    def _research_workflow(self, method_id: str) -> object:
        features, raw, workflow, assumptions = self.features, self.raw, self.workflow, self.assumptions
        if method_id == "earnings_review":
            return workflow.build_earnings_analysis(
                features, raw, consensus=assumptions.get("consensus")
            )
        if method_id == "catalyst_calendar":
            return workflow.build_catalyst_calendar(features, raw)
        if method_id == "thesis_tracker":
            return workflow.build_thesis_tracker(
                features, raw, direction=str(assumptions.get("direction") or "long")
            )
        if method_id == "morning_note":
            return workflow.build_morning_note(features, raw)
        if method_id == "quantitative_screen":
            workflow_features = dict(features)
            if not workflow_features.get("moat_known") and workflow_features.get("moat_total") is None:
                # UZI 3.9.4 preserves a missing moat as None, while this
                # older internal screen still performs one direct comparison.
                # Keep raw/features truthful and normalize only its reader copy.
                workflow_features["moat_total"] = 0
            return workflow.run_idea_screen(
                workflow_features,
                style=str(assumptions.get("style") or "quality"),
            )
        return workflow.build_sector_overview(features, raw)


def _run_native_calculation(
    operation: Literal["uzi.native_stock", "uzi.native_portfolio"],
    gaps: list[str],
    calculate: Callable[[], object],
) -> object:
    try:
        _initialize_native_imports()
        result = calculate()
    except Exception as exc:  # noqa: BLE001 - A native calculation failure belongs only to its own stock or portfolio.
        record_runtime_failure(operation, exc)
        gaps.append(f"native_exception:{type(exc).__name__}")
        result = None
    return result


def _execute_stock_method(
    method_id: str,
    snapshot_rows: Sequence[object],
    symbol: str,
    inputs: Mapping[str, object],
) -> tuple[_StockRow, bool]:
    raw = build_uzi_raw(snapshot_rows, symbol)
    dimensions = cast(Mapping[str, object], raw["dimensions"])
    assumptions = _method_assumptions(inputs, method_id)
    hard_gaps = _hard_input_gaps(method_id, assumptions)
    if hard_gaps:
        return {"symbol": symbol, "result": None, "data_gap": hard_gaps}, False
    quality_gaps = _method_quality_gaps(method_id, dimensions, assumptions)

    def calculate_stock() -> object:
        features = importlib.import_module("lib.stock_features").extract_features(raw, {})
        quality_gaps.extend(_feature_quality_gaps(method_id, features, assumptions))
        return _StockComputation(raw, features, assumptions).calculate(method_id, quality_gaps)

    result = _run_native_calculation("uzi.native_stock", quality_gaps, calculate_stock)
    completed = False
    if isinstance(result, dict):
        completed = not result.get("error")
        if not completed:
            quality_gaps.append("native_error")
        quality_gaps.extend(_parse_result_gaps(method_id, result))
    return {
        "symbol": symbol,
        "result": result,
        "data_gap": list(dict.fromkeys(quality_gaps)),
    }, completed


def _parse_holdings(inputs: Mapping[str, object]) -> list[dict[str, object]]:
    rows = cast(Iterable[object], inputs.get("portfolio_holdings") or [])
    holdings = [dict(row) for row in list(rows) if isinstance(row, dict)]
    for holding in holdings:
        if not str(holding.get("ticker") or "").strip():
            symbol = str(holding.get("symbol") or "").strip()
            if symbol:
                holding["ticker"] = symbol
    return holdings


def _allocation_holdings(holdings: list[dict[str, object]]) -> list[dict[str, object]]:
    native_holdings = []
    for holding in holdings:
        native_holding = dict(holding)
        if "market_value_yuan" not in native_holding:
            for field in ("market_value", "value"):
                amount = holding.get(field)
                if amount is not None:
                    native_holding["market_value_yuan"] = amount
                    break
        native_holdings.append(native_holding)
    return native_holdings


def _calculate_portfolio(
    method_id: str, inputs: Mapping[str, object], holdings: list[dict[str, object]], gaps: list[str]
) -> object:
    if method_id == "portfolio_rebalance":
        targets = inputs.get("asset_class_targets")
        native_holdings = _allocation_holdings(holdings)
        result = importlib.import_module("lib.deep_analysis_methods").build_portfolio_rebalance(
            native_holdings, targets
        )
        if not isinstance(targets, dict):
            gaps.append("native_defaults_used:portfolio_rebalance.target_allocation")
        return result
    if method_id == "returns_attribution":
        result = importlib.import_module("lib.tier1.returns_attrib").build_returns_attribution(
            holdings, inputs.get("benchmark_return")
        )
    else:
        threshold = inputs.get("drift_threshold")
        result = importlib.import_module("lib.tier1.rebalance").build_rebalance(
            holdings,
            inputs.get("rebalance_targets"),
            float(5.0 if threshold is None else cast(float | str, threshold)),
        )

    if any(holding.get("weight") is None for holding in holdings):
        gaps.append(f"native_defaults_used:{method_id}.weight_normalization")
    if method_id == "holding_rebalance":
        if not isinstance(inputs.get("rebalance_targets"), dict):
            gaps.append("native_defaults_used:holding_rebalance.equal_weight")
        gaps.append("native_defaults_used:holding_rebalance.fee_schedule")
    return result


def _execute_portfolio_method(method_id: str, inputs: Mapping[str, object]) -> dict[str, object]:
    holdings = _parse_holdings(inputs)
    gaps: list[str] = []
    if not holdings:
        gaps.append("portfolio_holdings_missing")
        result = None
    else:
        result = _run_native_calculation(
            "uzi.native_portfolio", gaps, lambda: _calculate_portfolio(method_id, inputs, holdings, gaps)
        )

    successful = False
    if isinstance(result, dict):
        if method_id == "returns_attribution":
            missing = result.get("missing_return_tickers")
            if missing:
                gaps.extend(f"native_warning:missing_return:{ticker}" for ticker in list(missing))
        successful = not result.get("error")
        if not successful:
            gaps.append("native_error")
    return {
        "method_id": method_id,
        "source_commit": UZI_SOURCE_COMMIT,
        "implementation": "vendored_uzi_3_9_2_pure_function",
        "results": [{"symbol": None, "result": result, "data_gap": gaps}],
        "quality_status": (
            "available" if successful and not gaps else "degraded" if successful else "data_gap"
        ),
        "data_gap": gaps,
        "assumptions": {
            key: inputs.get(key)
            for key in (
                "benchmark_return",
                "rebalance_targets",
                "drift_threshold",
                "asset_class_targets",
            )
            if key in inputs
        },
    }


def _initialize_native_imports() -> None:
    Uzi392FetcherRuntime(workspace_root=Path(__file__).resolve().parents[3] / "workspace")


def _dimension_available(value: object) -> bool:
    envelope = parse_optional_record(value)
    if envelope is None or envelope.get("error"):
        return False
    data = parse_optional_record(envelope.get("data"))
    if not data or data.get("placeholder") is True:
        return False
    metadata_only = {
        "source",
        "sources",
        "status",
        "provider",
        "provider_id",
        "retrieved_at",
        "fetched_at",
        "as_of",
        "fallback",
        "cached",
    }
    return any(
        not str(key).startswith("_")
        and str(key) not in metadata_only
        and item is not None
        and item != ""
        for key, item in data.items()
    )


def _method_assumptions(inputs: Mapping[str, object], method_id: str) -> dict[str, object]:
    all_assumptions = _parse_native_fields(inputs.get("method_assumptions"))
    specific = all_assumptions.get(method_id)
    if isinstance(specific, dict):
        assumptions = dict(specific)
    elif method_id == "model_update":
        assumptions = dict(_parse_native_fields(inputs.get("model_updates")))
    else:
        assumptions = {}
    return assumptions


def _parse_peer_features(raw: Mapping[str, object]) -> list[dict[str, object]]:
    peers = cast(Iterable[object], raw.get("similar_stocks") or [])
    return [
        {
            **row,
            "ticker": row.get("ticker") or row.get("code"),
            "pe": row.get("pe") or row.get("pe_ttm"),
            "market_cap_yi": row.get("market_cap_yi") or row.get("market_cap"),
        }
        for row in peers
        if isinstance(row, dict)
    ]


__all__ = ["UZI_NATIVE_METHOD_IDS", "build_uzi_raw", "execute_native_method"]
