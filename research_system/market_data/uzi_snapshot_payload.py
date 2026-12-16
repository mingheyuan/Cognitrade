"""Project native observations into each stored dimension without altering source data."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from research_system.common.numbers import first_yi_float
from research_system.contracts.native_fields import NativeFieldQuality
from research_system.market_data.dimension_contracts import DimensionContract
from research_system.market_data.native_field_contracts import native_field_quality


def _rows_from_provider(source: Mapping[str, Any], *aliases: str) -> list[object]:
    """Use the first populated series in provider precedence order."""
    for key in aliases:
        series = source.get(key)
        if series:
            return list(series)
    return []


def _unadjusted_prices(facts: Mapping[str, object], raw: Mapping[str, object]) -> list[object]:
    envelope = facts.get("_uzi_raw_result")
    for candidate in (
        envelope.get("_unadjusted_ohlcv") if isinstance(envelope, Mapping) else None,
        facts.get("_unadjusted_ohlcv"),
        raw.get("_unadjusted_ohlcv"),
    ):
        if isinstance(candidate, list) and candidate:
            return deepcopy(candidate)
    return []


def _research_items(*values: object) -> list[object]:
    output: list[object] = []
    for value in values:
        if value is None or value == "" or value == "—":
            continue
        if isinstance(value, list):
            output.extend(item for item in value if item not in (None, "", "—"))
        elif isinstance(value, Mapping):
            for key, item in value.items():
                if isinstance(item, list):
                    output.extend(item)
                elif item not in (None, "", "—", []):
                    output.append({"category": key, "value": item})
        else:
            output.append(value)
    return output


def _institution_observations(raw: Mapping[str, Any]) -> object:
    values = raw.get("institutions") or raw.get("institution_holders")
    if values:
        return values
    history = raw.get("institutional_history")
    if isinstance(history, Mapping):
        quarters = _rows_from_provider(history, "quarters")
        series = {
            "fund": _rows_from_provider(history, "fund"),
            "qfii": _rows_from_provider(history, "qfii"),
            "social_security": _rows_from_provider(history, "shehui"),
        }
        return [
            {"period": period, **{key: rows[i] if i < len(rows) else None for key, rows in series.items()}}
            for i, period in enumerate(quarters)
        ]
    return []


def _capital_events(raw: Mapping[str, Any]) -> object:
    if events := raw.get("events"):
        return events
    return [
        {"event_type": event_type, **dict(row)}
        for event_type, rows in (
            ("block_trade", _rows_from_provider(raw, "block_trades_recent", "block_trades")),
            ("unlock", _rows_from_provider(raw, "unlock_recent", "unlock")),
            ("unlock_schedule", _rows_from_provider(raw, "unlock_schedule")),
        )
        for row in rows
        if isinstance(row, Mapping)
    ]


@dataclass(frozen=True)
class _ProviderFields:
    raw: Mapping[str, Any]
    facts: Mapping[str, Any]
    symbol: str
    market: str
    observed_at: datetime
    unadjusted: list[object]

    def parse_basic(self) -> dict[str, object]:
        raw = self.raw
        price = first_yi_float(raw.get("price"))
        market_cap = first_yi_float(raw.get("market_cap_raw"), raw.get("market_cap"))
        shares = first_yi_float(raw.get("shares_outstanding"), raw.get("total_shares"))
        if shares is None and price is not None and price != 0 and market_cap is not None:
            shares = market_cap / price
        return {
            "symbol": str(raw.get("code") or self.symbol),
            "market": self.market,
            "industry": raw.get("industry"),
            "currency": raw.get("currency") or ("CNY" if self.market.upper().startswith("CN") else None),
            "price": price,
            "market_cap": market_cap,
            "shares_outstanding": shares,
            "observed_at": self.observed_at.isoformat(),
        }

    def parse_financials(self) -> dict[str, object]:
        raw = self.raw
        years = _rows_from_provider(raw, "financial_years")
        histories = {
            field: _rows_from_provider(raw, field + "_history")
            for field in ("revenue", "net_profit", "roe")
        }
        periods = [
            {
                "period": str(year),
                **{key: values[index] for key, values in histories.items() if index < len(values)},
            }
            for index, year in enumerate(years)
        ]
        return {"periods": periods, "latest": raw}

    def parse_kline(self) -> dict[str, object]:
        raw = self.raw
        history = self.facts.get("history")
        bars = history.get("bars") if isinstance(history, Mapping) else None
        series = self.unadjusted or raw.get("ohlcv") or bars or raw.get("bars") or raw.get("candles_60d")
        return {
            "ohlcv": list(series) if series else [],
            "corporate_actions": _rows_from_provider(raw, "corporate_actions"),
            "adjustment_factors": _rows_from_provider(raw, "adjustment_factors"),
            "indicators": raw.get("indicators") or {},
        }

    def parse_macro(self) -> dict[str, object]:
        raw = self.raw
        return {
            "observations": _research_items(
                raw.get("observations"),
                raw.get("web_search_snippets"),
                raw.get("macro_headlines_playwright"),
            )
        }

    def parse_peers(self) -> dict[str, object]:
        raw = self.raw
        # Top-level native rows take precedence over the host's nested comparison.
        comparison = raw.get("comparison")
        nested = comparison.get("peers") if isinstance(comparison, Mapping) else None
        rows = raw.get("peer_table") or raw.get("peers") or (nested if isinstance(nested, list) else [])
        return {
            "target": raw.get("self") or (raw.get("global_peer_comparison") or {}).get("target") or {},
            "peers": [row for row in rows if not isinstance(row, Mapping) or not row.get("is_self")],
            "classification_version": raw.get("classification_version") or raw.get("industry"),
        }

    def parse_chain(self) -> dict[str, object]:
        raw = self.raw
        return {
            "segments": raw.get("main_business_raw") or raw.get("main_business_breakdown") or [],
            "upstream": raw.get("upstream"),
            "downstream": raw.get("downstream"),
            "concentration": raw.get("concentration")
            or {"client": raw.get("client_concentration"), "supplier": raw.get("supplier_concentration")},
        }

    def parse_research(self) -> dict[str, object]:
        raw = self.raw
        return {
            "reports": _rows_from_provider(raw, "recent_reports", "reports"),
            "query_status": {"status": "success", "result_count": raw.get("report_count")},
            "summary": raw,
        }

    def parse_industry(self) -> dict[str, object]:
        raw = self.raw
        return {
            "classification": raw.get("classification") or raw.get("industry"),
            "valuation": raw.get("valuation") or raw.get("industry_pe"),
            "growth": raw.get("growth") or raw.get("industry_growth"),
            "tam": raw.get("tam") or raw.get("market_size"),
            "penetration": raw.get("penetration"),
            "cycle": raw.get("cycle") or raw.get("lifecycle"),
        }

    def parse_materials(self) -> dict[str, object]:
        raw = self.raw
        return {
            "exposure": {
                "core_material": raw.get("core_material"),
                "cost_share": raw.get("cost_share"),
                "import_dependency": raw.get("import_dep"),
                "detail": raw.get("materials_detail"),
            },
            "prices": _rows_from_provider(raw, "prices", "price_history_12m"),
        }

    def parse_futures(self) -> dict[str, object]:
        raw = self.raw
        return {
            "contract_mapping": raw.get("contract_mapping") or raw.get("linked_contract"),
            "prices": _rows_from_provider(raw, "prices", "contract_prices", "price_history_60d"),
            "trend": raw.get("contract_trend"),
        }

    def parse_valuation(self) -> dict[str, object]:
        raw = self.raw
        valuation_history = (
            raw.get("history")
            or raw.get("valuation_history")
            or self.facts.get("valuation_history")
            or raw.get("pe_history")
            or []
        )
        return {
            "pe": raw.get("pe"),
            "pb": raw.get("pb"),
            "history": list(valuation_history) if isinstance(valuation_history, (list, tuple)) else [],
            "percentiles": {"pe": raw.get("pe_quantile"), "pb": raw.get("pb_quantile")},
            "industry_pe": raw.get("industry_pe"),
            "denominators": raw.get("denominators") or {},
            "shares_outstanding": raw.get("shares_outstanding") or raw.get("total_shares"),
        }

    def parse_governance(self) -> dict[str, object]:
        raw = self.raw
        return {
            "controller": raw.get("controller") or raw.get("actual_controller"),
            "pledges": _rows_from_provider(raw, "pledge", "pledges"),
            "ownership_changes": _rows_from_provider(raw, "insider_trades_1y", "ownership_changes"),
            "penalties": _rows_from_provider(raw, "penalties", "punishments"),
        }

    def parse_capital_flow(self) -> dict[str, object]:
        raw = self.raw
        north = raw.get("northbound") or raw.get("hsgt")
        if isinstance(north, Mapping):
            northbound = _rows_from_provider(north, "flow_history", "history", "rows")
        else:
            northbound = list(north) if north else []
        institutions = _institution_observations(raw)
        events = _capital_events(raw)
        return {
            "money_flow": raw.get("money_flow")
            or raw.get("main_flow")
            or raw.get("recent_flows")
            or raw.get("main_fund_flow_20d"),
            "northbound": northbound,
            "margin": raw.get("margin") or raw.get("margin_detail") or raw.get("margin_recent"),
            "shareholder_counts": raw.get("shareholder_counts")
            or raw.get("holder_counts")
            or raw.get("holder_count_history"),
            "institutions": institutions,
            "events": events,
        }

    def parse_policy(self) -> dict[str, object]:
        raw = self.raw
        return {
            "policies": _research_items(
                raw.get("policies"),
                raw.get("snippets"),
                {key: raw.get(key) for key in ("policy_dir", "subsidy", "monitoring", "anti_trust")},
            )
        }

    def parse_moat(self) -> dict[str, object]:
        raw = self.raw
        return {
            "factors": raw.get("factors")
            or raw.get("scores")
            or {key: raw.get(key) for key in ("intangible", "switching", "network", "scale")},
            "research_and_development": raw.get("research_and_development") or raw.get("rd_summary"),
        }

    def parse_events(self) -> dict[str, object]:
        raw = self.raw
        events = _research_items(
            raw.get("events"), raw.get("event_timeline"), raw.get("recent_notices"), raw.get("recent_news")
        )
        return {
            "events": events,
            "query_status": {
                "status": "success" if raw else "unknown",
                "notice_count": raw.get("disclosures_count"),
                "news_count": raw.get("news_count"),
            },
            "truncation": raw.get("truncation") or {"latest_policy_cap": 30},
        }

    def parse_lhb(self) -> dict[str, object]:
        raw = self.raw
        records = raw.get("lhb_records") or raw.get("records") or []
        return {
            "records": list(records),
            "query_status": {
                "status": "success" if "lhb_count_30d" in raw else "unknown",
                "result_count": len(records),
                "listing_days": raw.get("lhb_count_30d"),
            },
        }

    def parse_sentiment(self) -> dict[str, object]:
        raw = self.raw
        return {
            "items": _research_items(
                raw.get("items"),
                raw.get("news_samples"),
                raw.get("platform_snippets"),
                raw.get("news_multi_source"),
            ),
            "query_status": {
                "platforms": raw.get("platform_hits"),
                "news_sources_ok": raw.get("news_sources_ok"),
                "data_available": raw.get("sentiment_data_available"),
            },
        }

    def parse_trap(self) -> dict[str, object]:
        raw = self.raw
        signals = _rows_from_provider(raw, "signals")
        if not signals:
            hits = {
                str(row.get("signal") or row.get("id") or index): row
                for index, row in enumerate(_rows_from_provider(raw, "signals_hit_detail"))
                if isinstance(row, Mapping)
            }
            signals = [
                {
                    "id": index,
                    "status": "hit" if str(index) in hits else "insufficient",
                    "evidence": hits.get(str(index)),
                }
                for index in range(1, 9)
            ]
        return {"signals": signals}

    def parse_contests(self) -> dict[str, object]:
        raw = self.raw
        return {
            "results": _research_items(
                raw.get("results"), raw.get("xueqiu_cubes"), raw.get("tgb_mentions"), raw.get("ths_simu")
            ),
            "authorization_status": raw.get("authorization_status")
            or (raw.get("xueqiu_meta") or {}).get("status")
            or "unknown",
            "query_status": raw.get("query_status") or raw.get("summary") or {},
        }

    def parse_fund_holders(self) -> dict[str, object]:
        raw = self.raw
        holder_data = raw.get("fund_managers") or raw
        if not isinstance(holder_data, Mapping):
            holder_data = {"funds": holder_data if isinstance(holder_data, list) else []}
        return {
            "reporting_period": holder_data.get("reporting_period")
            or holder_data.get("quarter")
            or holder_data.get("period"),
            "funds": holder_data.get("funds")
            or holder_data.get("holders")
            or holder_data.get("fund_managers")
            or [],
            "top_holders": holder_data.get("top_holders")
            or holder_data.get("top100")
            or holder_data.get("funds")
            or [],
            "nav_history": holder_data.get("nav_history") or holder_data.get("fund_stats") or [],
        }

    def parse_similar_stocks(self) -> dict[str, object]:
        raw = self.raw
        rows = raw.get("similar_stocks") or raw.get("stocks")
        return {
            "classification_version": raw.get("classification_version")
            or raw.get("industry")
            or "uzi-3.9.4-static-map",
            "stocks": list(rows) if isinstance(rows, list) else [],
        }


_PROJECTIONS: dict[str, Callable[[_ProviderFields], dict[str, object]]] = {
    "0_basic": _ProviderFields.parse_basic,
    "1_financials": _ProviderFields.parse_financials,
    "2_kline": _ProviderFields.parse_kline,
    "3_macro": _ProviderFields.parse_macro,
    "4_peers": _ProviderFields.parse_peers,
    "5_chain": _ProviderFields.parse_chain,
    "6_research": _ProviderFields.parse_research,
    "7_industry": _ProviderFields.parse_industry,
    "8_materials": _ProviderFields.parse_materials,
    "9_futures": _ProviderFields.parse_futures,
    "10_valuation": _ProviderFields.parse_valuation,
    "11_governance": _ProviderFields.parse_governance,
    "12_capital_flow": _ProviderFields.parse_capital_flow,
    "13_policy": _ProviderFields.parse_policy,
    "14_moat": _ProviderFields.parse_moat,
    "15_events": _ProviderFields.parse_events,
    "16_lhb": _ProviderFields.parse_lhb,
    "17_sentiment": _ProviderFields.parse_sentiment,
    "18_trap": _ProviderFields.parse_trap,
    "19_contests": _ProviderFields.parse_contests,
    "6_fund_holders": _ProviderFields.parse_fund_holders,
    "similar_stocks": _ProviderFields.parse_similar_stocks,
}


def _payload_envelope(
    raw: Mapping[str, object],
    facts: Mapping[str, object],
) -> dict[str, object]:
    payload: dict[str, object] = {"raw": raw}
    native = facts.get("_uzi_raw_result")
    if isinstance(native, Mapping):
        # Native self-review distinguishes a top-level error from a pipeline error.
        payload["_uzi_raw_result"] = {
            key: item for key, item in native.items() if key != "_unadjusted_ohlcv"
        }
    execution = facts.get("_uzi_execution")
    if isinstance(execution, Mapping) and execution.get("input_contract"):
        brief = {key: execution[key] for key in ("lane", "input_contract") if key in execution}
        budget = execution.get("search_budget")
        if isinstance(budget, Mapping):
            brief["search_budget"] = deepcopy(dict(budget))
        payload["_uzi_execution"] = brief
    return payload


def _path_present(payload: Mapping[str, object], path: str) -> bool:
    value: object = payload
    for token in path.split("."):
        if not isinstance(value, Mapping) or token not in value:
            return False
        value = value[token]
    if value is None or value == "":
        return False
    return not (isinstance(value, (list, dict, tuple)) and not value)


def _frozen_errors(contract: DimensionContract, payload: Mapping[str, Any]) -> list[str]:
    can_be_empty = {row.path for row in contract.field_query_requirements if row.allow_empty}
    errors = [
        f"missing normalized field: {field}"
        for field in contract.required_fields
        if field not in can_be_empty and not _path_present(payload, field)
    ]
    if contract.dimension == "2_kline" and len(payload["ohlcv"]) < 260:
        errors.append("unadjusted OHLCV has fewer than 260 trading days")
    if contract.dimension == "4_peers" and len(payload["peers"]) < 3:
        errors.append("fewer than three valid comparable companies")
    if contract.dimension == "18_trap" and any(
        row.get("status") == "insufficient" for row in payload["signals"] if isinstance(row, Mapping)
    ):
        errors.append("one or more trap signals lack evidence")
    return list(dict.fromkeys(errors))


@dataclass(frozen=True)
class SnapshotPayload:
    fields: dict[str, object]
    errors: list[str]
    native_quality: NativeFieldQuality | None
    unadjusted: bool

    @classmethod
    def from_provider(
        cls,
        contract: DimensionContract,
        raw: Mapping[str, Any],
        *,
        facts: Mapping[str, Any],
        symbol: str,
        market: str,
        observed_at: datetime,
    ) -> SnapshotPayload:
        dimension = contract.dimension
        payload = _payload_envelope(raw, facts)
        prices = _unadjusted_prices(facts, raw) if dimension == "2_kline" else []
        project = _PROJECTIONS.get(dimension)
        if project is not None:
            fields = _ProviderFields(raw, facts, symbol, market, observed_at, prices)
            payload.update(project(fields))
        if contract.field_contract_basis == "native_uzi":
            quality = native_field_quality(dimension, {"raw": raw})
            missing = quality["missing_required"]
            errors = [f"native required field missing: {field}" for field in missing]
        else:
            quality = None
            errors = _frozen_errors(contract, payload)
        return cls(payload, errors, quality, bool(prices))
