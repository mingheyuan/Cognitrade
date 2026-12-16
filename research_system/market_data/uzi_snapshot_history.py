"""Field-query provenance and historical availability for UZI snapshots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, TypedDict, cast

from research_system.common.records import parse_optional_list, parse_optional_mapping
from research_system.market_data.contracts import SnapshotStatus
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionContract,
)
from research_system.market_data.historical import (
    HistoricalCapability,
    capability_for_dimension,
    historical_provider_revision,
)
from research_system.market_data.native_field_contracts import (
    native_allowed_empty_fields,
)

_SUCCESS = {"available", "success", "succeeded"}
_COMPLETED = _SUCCESS | {"verified_empty", "no_data"}
_NOT_REQUESTED = {"not_queried", "not_configured", "not_supported", "skipped"}
_RETRYABLE = {"provider_unavailable", "rate_limited", "timeout", "parse_failed"}
_PRICE_DIMENSIONS = {"8_materials", "9_futures"}
_PRICE_ACTIONS = {"corporate_actions", "adjustment_factors"}
_FIELD_PATHS: dict[str, tuple[str, ...]] = {
    "0_basic": ("price", "market_cap"),
    "1_financials": ("periods",),
    "2_kline": ("ohlcv", "corporate_actions", "adjustment_factors"),
    "3_macro": ("observations",),
    "4_peers": ("peers",),
    "5_chain": ("segments",),
    "6_research": ("reports",),
    "7_industry": ("industry",),
    "8_materials": ("prices",),
    "9_futures": ("prices",),
    "10_valuation": ("history",),
    "11_governance": ("pledges", "ownership_changes"),
    "12_capital_flow": ("money_flow", "northbound", "margin", "events"),
    "13_policy": ("policies",),
    "15_events": ("events",),
    "16_lhb": ("records",),
    "17_sentiment": ("items",),
    "18_trap": ("signals",),
    "6_fund_holders": ("funds",),
    "similar_stocks": ("stocks",),
}
_WINDOWS = {
    "2_kline": 550,
    "6_research": 365,
    "11_governance": 365,
    "12_capital_flow": 365,
    "15_events": 180,
    "16_lhb": 30,
    "17_sentiment": 30,
    "19_contests": 30,
}
_ALIASES = {
    "market_cap": ("market_cap", "market_cap_raw"),
    "percentiles": ("percentiles", "pe_quantile", "pb_quantile"),
    "records": ("records", "lhb_records", "lhb_statistics"),
    "items": ("items", "news_samples", "platform_snippets", "news_multi_source"),
    "classification": ("classification", "industry"),
    "research_and_development": ("research_and_development", "rd_summary"),
}
_Outcome = Literal["available", "partial", "verified_empty", "retryable_failure", "unavailable"]


class _Coverage(TypedDict):
    recoverable_fields: list[str]
    current_only_fields: list[str]
    present_fields: list[str]
    missing_fields: list[str]


class _NativeQuality(TypedDict):
    quality: str
    present_fields: list[str]
    required_fields: list[str]
    optional_fields: list[str]
    data_gaps: list[str]


def parse_source_trace(snapshot: Mapping[str, Any]) -> list[dict[str, object]]:
    return [dict(row) for row in snapshot.get("source_trace") or [] if isinstance(row, Mapping)]


@dataclass(frozen=True)
class _Attempt:
    row: Mapping[str, Any]
    status: str

    @classmethod
    def from_provider(cls, row: Mapping[str, Any]) -> _Attempt:
        # Native quality uses the lowercased token as supplied. The query
        # manifest and the frozen availability rules also strip whitespace.
        return cls(row, str(row.get("status") or "").lower())

    def source_result(self, provider: str) -> dict[str, object]:
        row = self.row
        status = self.status.strip()
        result: dict[str, object] = {
            "source": str(row.get("provider_id") or row.get("source_id") or provider),
            "status": "success" if status in _COMPLETED else status or "unknown",
            "result_count": int(row.get("in_window_count", row.get("count")) or 0),
        }
        for key in ("symbol", "query_window", "request_executed", "bounded_query_completed", "date_filter"):
            if key in row:
                result[key] = row[key]
        if row.get("reason_code"):
            result["reason_code"] = row["reason_code"]
        return result

    def failure_message(self) -> str:
        row = self.row
        name = str(row.get("provider_id") or row.get("source_id") or "unknown_provider")
        error = str(row.get("error_type") or "").strip()
        return f"{name}: {row['status']}" + (f" ({error})" if error else "")


def _price_query(raw: Mapping[str, object], field: str) -> dict[str, object] | None:
    """An empty normalized list grants no proof of a dividend or factor query."""
    queries = parse_optional_mapping(raw.get("field_queries"))
    proof = parse_optional_mapping(queries.get(field)) if queries is not None else None
    if parse_optional_list(raw.get(field)) is None or proof is None:
        return None
    return {**deepcopy(dict(proof)), "query_scope": "field", "field": field}


def _query_window(
    start: str,
    end: str,
    sources: list[dict[str, object]],
    count: int,
) -> dict[str, object]:
    return {
        "query_window": {"start": start, "end": end},
        "required_sources": list(dict.fromkeys(row["source"] for row in sources)),
        "sources": sources,
        "result_count": count,
    }


def _row_count(value: object) -> int:
    return len(value) if isinstance(value, (list, tuple, dict)) else 0


def _required_sources(
    dimension: str,
    provider: str,
    payload: Mapping[str, object],
    attempts: Sequence[_Attempt],
) -> list[dict[str, object]]:
    summaries = (
        attempt.source_result(provider)
        for attempt in attempts
        if dimension not in _PRICE_DIMENSIONS or attempt.row.get("query_scope") == "futures_prices"
    )
    sources = [row for row in summaries if row["status"] not in _NOT_REQUESTED]
    if dimension == "16_lhb" and native_allowed_empty_fields(dimension, payload).get("lhb_records"):
        # An authoritative zero-event observation completes this provider chain.
        sources = [row for row in sources if row["source"] == provider and row["status"] == "success"]
    return sources


def _historical_queries(
    dimension: str,
    provider: str,
    day: date,
    reconstruction: Mapping[str, object],
    payload: Mapping[str, object],
    raw: Mapping[str, object],
    attempts: Sequence[_Attempt],
) -> dict[str, object]:
    end = day.isoformat()
    start = str(reconstruction.get("window_start") or end)
    sources = _required_sources(dimension, provider, payload, attempts)
    queries: dict[str, object] = {}
    total = 0
    for path in _FIELD_PATHS.get(dimension, ()):
        value = payload.get(path)
        # A scalar contributes one observation to the total and no rows to the field query.
        if isinstance(value, (list, tuple, dict)):
            count = len(value)
            total += count
        else:
            count = 0
            total += int(value is not None)
        if dimension == "2_kline" and path in _PRICE_ACTIONS:
            proof = _price_query(raw, path)
            if proof is not None:
                queries[path] = proof
        else:
            queries[path] = _query_window(start, end, sources, count)
    summary = _query_window(start, end, sources, total)
    if queries:
        summary["field_queries"] = queries
    return summary


def _live_proof(raw: Mapping[str, object], dimension: str, field: str, count: int) -> bool:
    if count:
        return True
    query = raw.get("query_status")
    if isinstance(query, Mapping) and str(query.get("status") or "").strip().lower() in _SUCCESS:
        return True
    coverage = raw.get("source_coverage")
    key = {"pledges": "pledge", "ownership_changes": "insider_trades_1y"}.get(field, field)
    if isinstance(coverage, Mapping) and str(coverage.get(key) or "").strip().lower() == "available":
        return True
    return (
        dimension == "16_lhb"
        and field == "records"
        and str(raw.get("observation_status") or "").lower() in {"verified_empty", "verified_non_empty"}
    )


def live_query_manifest(
    *,
    contract: DimensionContract,
    provider: str,
    as_of_date: date,
    payload: Mapping[str, object],
    raw: Mapping[str, object],
    field_sources: object,
) -> dict[str, object]:
    if contract.field_contract_basis == "native_uzi":
        queries = raw.get("field_queries")
        return {"field_queries": deepcopy(dict(queries))} if isinstance(queries, Mapping) else {}
    sources = field_sources if isinstance(field_sources, Mapping) else {}
    dimension = contract.dimension
    fields: dict[str, object] = {}
    for requirement in contract.field_query_requirements:
        path = requirement.path
        if dimension == "2_kline" and path in _PRICE_ACTIONS:
            proof = _price_query(raw, path)
            if proof is not None:
                fields[path] = proof
            continue
        count = _row_count(payload.get(path))
        if _live_proof(raw, dimension, path, count):
            source = str(sources.get(path) or sources.get("$") or provider).strip()
            days = max(requirement.minimum_window_days, _WINDOWS.get(dimension, 1))
            fields[path] = _query_window(
                (as_of_date - timedelta(days=days)).isoformat(),
                as_of_date.isoformat(),
                [{"source": source, "status": "success", "result_count": count}],
                count,
            )
    return {"field_queries": fields} if fields else {}


def _meaningful(value: object) -> bool:
    if value is None or value == "" or value == "—":
        return False
    if isinstance(value, Mapping):
        meaningful = any(_meaningful(item) for item in value.values())
    elif isinstance(value, (list, tuple, set)):
        insufficient = all(
            isinstance(item, Mapping) and str(item.get("status") or "").strip().lower() == "insufficient"
            for item in value
        )
        meaningful = not insufficient and any(_meaningful(item) for item in value)
    else:
        meaningful = True
    return meaningful


def _historical_coverage(
    raw: Mapping[str, object],
    payload: Mapping[str, object],
    reconstruction: Mapping[str, Any],
    capability: HistoricalCapability,
    native: _NativeQuality | None,
) -> _Coverage:
    if native is not None:
        return cast(
            _Coverage,
            {
                **native,
                "native_quality": native["quality"],
                "recoverable_fields": native["required_fields"] + native["optional_fields"],
                "current_only_fields": [],
                "missing_fields": native["data_gaps"],
            },
        )
    recoverable = list(reconstruction.get("recoverable_fields") or capability.recoverable_fields)
    current = list(reconstruction.get("current_only_fields") or capability.current_only_fields)
    present = [
        field
        for field in recoverable
        if any(
            _meaningful(payload.get(key)) or _meaningful(raw.get(key)) for key in _ALIASES.get(field, (field,))
        )
    ]
    return {
        "recoverable_fields": recoverable,
        "current_only_fields": current,
        "present_fields": present,
        "missing_fields": [key for key in recoverable if key not in present],
    }


def _benchmark_only(
    attempts: Sequence[_Attempt],
    raw: Mapping[str, object],
    coverage: _Coverage,
) -> bool:
    requested = [
        entry
        for entry in attempts
        if entry.row.get("request_executed") is not False and entry.status not in {"not_queried", "disabled"}
    ]
    return bool(
        raw.get("benchmark")
        and not coverage["present_fields"]
        and any(
            entry.row.get("interface") == "akshare.index_zh_a_hist"
            and entry.row.get("request_executed") is True
            for entry in requested
        )
        and all(entry.status in _SUCCESS for entry in requested)
    )


def _native_outcome(
    declared: str,
    quality: str,
    raw: Mapping[str, object],
    attempts: Sequence[_Attempt],
    permits_empty: bool,
) -> _Outcome:
    executed = {
        entry.status
        for entry in attempts
        if entry.row.get("request_executed") is not False
        and entry.status not in _NOT_REQUESTED
        and entry.status != "disabled"
    }
    if not raw and executed.intersection(_RETRYABLE | {"failed"}):
        return "retryable_failure"
    if not raw and permits_empty and executed and executed.issubset(_COMPLETED):
        return "verified_empty"
    if declared in _RETRYABLE | {"error", "failed"}:
        return "retryable_failure"
    if declared in {"data_gap", "no_data", "missing_result", "assumption_only"}:
        return "unavailable"
    if quality == "full":
        return "available"
    return "partial" if quality == "partial" else "unavailable"


def _empty_price_window(attempts: Sequence[_Attempt]) -> bool:
    prices = [item.row for item in attempts if item.row.get("query_scope") == "futures_prices"]
    return bool(prices) and all(
        row.get("request_executed") is True
        and row.get("bounded_query_completed") is True
        and row.get("status") == "no_data"
        and row.get("in_window_count") == 0
        for row in prices
    )


def _frozen_outcome(
    capability: HistoricalCapability,
    coverage: _Coverage,
    attempts: Sequence[_Attempt],
    observation: str,
    empty_policy: bool,
    benchmark_only: bool,
    permits_empty: bool,
) -> _Outcome:
    statuses = {entry.status.strip() for entry in attempts}
    present = set(coverage["present_fields"])
    failures = statuses.intersection(_RETRYABLE)
    if observation == "partially_verified_empty":
        return "partial"
    if failures and not present:
        return "retryable_failure"
    if empty_policy or benchmark_only:
        return "unavailable"
    if capability.dimension in _PRICE_DIMENSIONS:
        if failures:
            return "partial"
        if not present:
            return "verified_empty" if permits_empty and _empty_price_window(attempts) else "unavailable"
    if present:
        complete = present.issuperset(coverage["recoverable_fields"]) and not coverage["current_only_fields"]
        return "available" if complete else "partial"
    if not statuses.intersection(_COMPLETED):
        return "unavailable"
    if permits_empty:
        return "verified_empty"
    # A successful inputs-only request cannot produce the final derived fields on retry.
    return "unavailable" if capability.implementation_status == "inputs_only" else "retryable_failure"


def _outcome(
    capability: HistoricalCapability,
    attempts: Sequence[_Attempt],
    raw: Mapping[str, object],
    facts: Mapping[str, object],
    coverage: _Coverage,
    declared_status: str,
    native: _NativeQuality | None,
    envelope_error: bool,
    benchmark_only: bool,
) -> _Outcome:
    dimension = capability.dimension
    # The original empty-result policy comes from the default contract even for frozen snapshots.
    empty = DEFAULT_DIMENSION_REGISTRY.get(dimension).permits_verified_empty
    non_price_empty = empty and dimension not in _PRICE_DIMENSIONS
    observation = str(raw.get("observation_status") or facts.get("observation_status") or "").lower()
    if envelope_error:
        return "retryable_failure"
    if observation == "verified_empty" and non_price_empty:
        return "verified_empty"
    if native is not None:
        return _native_outcome(declared_status, native["quality"], raw, attempts, non_price_empty)
    return _frozen_outcome(
        capability,
        coverage,
        attempts,
        observation,
        dimension == "13_policy" and facts.get("policy_query_status") == "empty",
        benchmark_only,
        empty,
    )


def _receipt(outcome: _Outcome, coverage: _Coverage, attempts: Sequence[_Attempt]) -> dict[str, object]:
    if outcome == "partial":
        missing = coverage["missing_fields"]
        present = coverage["present_fields"]
        return {
            "partial_disclosure": {
                "excluded_from_scoring": False,
                "reason_code": "historical_fields_partial",
                "missing_fields": list(missing),
                "retryable": any(row.status.strip() in _RETRYABLE for row in attempts),
                "message": (
                    f"已恢复 {len(present)} 个历史字段；仍缺少：{', '.join(missing)}"
                    if missing
                    else "历史来源仅完成部分验证"
                ),
            }
        }
    if outcome == "verified_empty":
        return {
            "verified_empty_disclosure": {
                "reason_code": "historical_bounded_zero",
                "message": "规定的历史来源已完成有界查询，结果为零条",
            },
            "native_empty_observation": {
                "observation_status": "verified_empty",
                "query_status": {"status": "success", "result_count": 0},
            },
        }
    if outcome == "retryable_failure":
        descriptions = [row.failure_message() for row in attempts if row.status.strip() in _RETRYABLE]
        return {
            "provider_failure": {
                "reason_code": "historical_provider_failure",
                "message": "；".join(descriptions) or "历史数据源本次未返回可用结果",
                "retryable": True,
            }
        }
    return {}


def _archive_gap(
    dimension: str,
    missing_fields: list[str],
    attempts: Sequence[_Attempt],
) -> dict[str, object]:
    statuses = {row.status for row in attempts}
    archive_gap = "no_data" in statuses and not statuses.intersection(_SUCCESS)
    if archive_gap:
        note = "当前限量候选中未获得截止日前可用记录，不代表历史没有记录；"
    elif dimension == "4_peers":
        note = "历史可比公司集合及比较数据重建尚未接通；"
    else:
        note = "当前历史路径仅支持素材采集，尚未完成目标字段的规范化或派生；"
    return {
        "reason_code": "bounded_archive_gap" if archive_gap else "normalization_or_derivation_missing",
        "message": note + f"缺少 {', '.join(missing_fields)}。需完善历史派生/归档适配，原样重试不能保证补齐。",
        "retryable": False,
        "implementation_status": "inputs_only",
        "missing_fields": missing_fields,
    }


def _gap_codes_from_provider(fields: Mapping[str, Any]) -> Sequence[str]:
    # Some providers omit diagnostics or send null when no gap was reported.
    return fields.get("data_gap") or []


def _degradation(
    capability: HistoricalCapability,
    attempts: Sequence[_Attempt],
    raw: Mapping[str, Any],
    facts: Mapping[str, Any],
    coverage: _Coverage,
    benchmark_only: bool,
) -> dict[str, object]:
    dimension = capability.dimension
    details: dict[str, object] = {
        "safe_for_report": True,
        "excluded_from_scoring": True,
        "reason_code": "historical_reconstruction_incomplete",
        "message": "历史来源已自动查询，但结果不足以满足严格维度合同",
        "attempted_reconstruction": True,
    }
    if dimension == "6_fund_holders" and "fund_holders_publication_dates_missing" in _gap_codes_from_provider(
        facts
    ):
        details.update(
            reason_code="fund_holders_publication_dates_missing",
            retryable=False,
            message="当前基金持股表只有持仓截止日期，没有公开披露日期或历史版本证明；不能把报告期当作当时可见日期，也不能认定历史无持仓。需补充可信历史披露归档。",
        )
    if dimension == "13_policy" and facts.get("policy_query_status") == "empty":
        details.update(
            reason_code="bounded_archive_gap",
            retryable=False,
            message="历史公告查询成功，但在实际查询范围内没有匹配政策记录；这不代表没有历史政策。需补充官方政策归档，而非重复同一公告查询。",
        )
    if dimension in _PRICE_DIMENSIONS:
        gap_codes = set(_gap_codes_from_provider(raw)) | set(_gap_codes_from_provider(facts))
        if "industry_material_mapping_missing" in gap_codes:
            details.update(
                reason_code="industry_material_mapping_missing",
                retryable=False,
                attempted_reconstruction=False,
                message="截止日行业尚未匹配到原料/期货合约，未执行价格查询；这不代表历史价格为空。需补齐历史行业依据或合约映射。",
            )
        else:
            details.update(
                reason_code="historical_price_query_unproven",
                retryable=False,
                message="没有可核验的历史合约价格查询记录，不能将通用 no_data 或依赖查询成功视为已核实为空。",
            )
    if capability.implementation_status == "inputs_only":
        details.update(_archive_gap(dimension, coverage["missing_fields"], attempts))
    if benchmark_only:
        details.update(
            reason_code="normalization_or_derivation_missing",
            retryable=False,
            implementation_status="inputs_only",
            missing_fields=coverage["missing_fields"],
            message="历史指数接口已返回，但当前路径未接通原生宏观六组证据与派生；指数行情不能替代宏观研究，原样重试不能补齐 observations。",
        )
    return details


def historical_query_manifest(
    *,
    dimension: str,
    provider: str,
    as_of_date: date,
    reconstruction: Mapping[str, Any],
    payload: Mapping[str, object],
    raw: Mapping[str, Any],
    facts: Mapping[str, Any],
    source_trace: Sequence[Mapping[str, object]],
    declared_status: str,
    field_quality: Mapping[str, object] | None,
    envelope_error: bool,
) -> tuple[dict[str, object], SnapshotStatus]:
    manifest: dict[str, object] = {"historical_reconstruction": reconstruction}
    if revision := historical_provider_revision(dimension):
        manifest["historical_provider_revision"] = revision
    capability = capability_for_dimension(dimension)
    if capability.implementation_status == "inputs_only":
        manifest["historical_capability"] = {
            "strategy": capability.strategy,
            "implementation_status": capability.implementation_status,
        }
    attempts = [_Attempt.from_provider(row) for row in source_trace]
    manifest.update(
        _historical_queries(
            dimension,
            provider,
            as_of_date,
            reconstruction,
            payload,
            raw,
            attempts,
        )
    )
    native = cast(_NativeQuality | None, field_quality)
    coverage = _historical_coverage(raw, payload, reconstruction, capability, native)
    manifest["field_coverage"] = coverage
    benchmark = dimension == "3_macro" and _benchmark_only(attempts, raw, coverage)
    outcome = _outcome(
        capability,
        attempts,
        raw,
        facts,
        coverage,
        declared_status,
        native,
        envelope_error,
        benchmark,
    )
    manifest["collection_outcome"] = outcome
    if outcome == "unavailable":
        manifest["degradation"] = _degradation(capability, attempts, raw, facts, coverage, benchmark)
        if benchmark:
            manifest["historical_capability"] = {
                "strategy": capability.strategy,
                "implementation_status": "inputs_only",
                "input_collection": "historical_benchmark",
                "native_derivation": "not_implemented",
            }
    else:
        manifest.update(_receipt(outcome, coverage, attempts))
    if outcome == "verified_empty":
        status = SnapshotStatus.VERIFIED_EMPTY
    elif outcome in {"retryable_failure", "unavailable"}:
        status = SnapshotStatus.DATA_GAP
    else:
        status = SnapshotStatus.AVAILABLE
    return manifest, status
