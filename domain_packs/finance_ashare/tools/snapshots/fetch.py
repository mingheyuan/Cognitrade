"""Project a native collection without changing dimension or root evidence."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, NotRequired, Protocol, TypedDict

from research_system.adapters.vendors.provider_execution import (
    classify_provider_exception,
    failure_facts,
)
from research_system.common.records import parse_record, parse_values
from research_system.runtime.platform.settings import Settings

from . import UZI_FETCHER_BY_SNAPSHOT_TYPE
from .pit import bind_historical_failure, parse_point_in_time_snapshot
from .quality import parse_pipeline_quality, positive_dimension_value
from .recovery.valuation import valuation_has_core

_BONUS_FIELDS = {"fund_holders": "fund_managers", "similar_stocks": "similar_stocks"}
_ROOT_FIELDS = ("ticker", "market", "code", "full", "fetched_at")


class _Execution(TypedDict):
    lane: str
    fallback_reason: object
    input_contract: NotRequired[object]
    search_budget: NotRequired[dict[str, object]]


def _parse_execution(value: object) -> _Execution:
    # A pre-lane result carries no execution metadata.
    if isinstance(value, dict):
        execution: _Execution = {
            "lane": str(value.get("lane") or "unknown"),
            "fallback_reason": value.get("fallback_reason"),
        }
        if contract := value.get("input_contract"):
            execution["input_contract"] = contract
        budget = value.get("search_budget")
        if isinstance(budget, dict):
            execution["search_budget"] = budget
        return execution
    return {"lane": "unknown", "fallback_reason": None}


def _capture_fields(
    result: Mapping[str, object], keys: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    return {key: {"present": key in result, "value": result.get(key)} for key in keys}


def _parse_dimension_data(raw: Mapping[str, object] | None) -> dict[str, object]:
    data = raw.get("data") if raw is not None else None
    return dict(data) if isinstance(data, dict) else {}


@dataclass(frozen=True)
class _Dimension:
    fetcher_id: str
    raw: Mapping[str, Any] | None
    data: dict[str, object]
    bonus_key: str | None
    bonus_value: object
    diagnostic: Mapping[str, Any] | None
    pipeline: Mapping[str, Any]
    industry: str | None

    @classmethod
    def from_provider(
        cls, result: Mapping[str, object], snapshot_type: str
    ) -> _Dimension:
        fetcher_id = UZI_FETCHER_BY_SNAPSHOT_TYPE[snapshot_type]
        fields = result.get("dimensions")
        dimensions = fields if isinstance(fields, dict) else {}
        raw = dimensions.get(fetcher_id)
        bonus_key = _BONUS_FIELDS.get(snapshot_type)
        bonus = result.get("_uzi_bonus_results")
        # Wave 3 emits root lists separately from the fetcher's diagnostic envelope.
        if (
            bonus_key is not None
            and isinstance(bonus, dict)
            and isinstance(bonus.get(bonus_key), dict)
        ):
            raw = bonus[bonus_key]
        raw = raw if isinstance(raw, dict) else None
        data = _parse_dimension_data(raw)
        value = result.get(bonus_key) if bonus_key is not None else None
        if bonus_key is not None and bonus_key in result:
            data[bonus_key] = value
        diagnostic = raw
        if (
            raw is None
            and isinstance(value, dict)
            and "data" in value
            and ("source" in value or isinstance(value.get("_pipeline"), dict))
        ):
            diagnostic = value
        pipeline = diagnostic.get("_pipeline") if diagnostic is not None else None
        basic = dimensions.get("0_basic")
        basic_data = basic.get("data") if isinstance(basic, dict) else None
        industry = (
            str(basic_data.get("industry") or "").strip()
            if isinstance(basic_data, dict)
            else None
        )
        return cls(
            fetcher_id,
            raw,
            data,
            bonus_key,
            value,
            diagnostic,
            pipeline if isinstance(pipeline, dict) else {},
            industry or None,
        )


@dataclass(frozen=True)
class _Outcome:
    status: str
    error: str
    source: str
    fallback: bool


def _parse_outcome(dimension: _Dimension, lane: str) -> _Outcome:
    diagnostic = dimension.diagnostic or {}
    pipeline = dimension.pipeline
    error = str(
        diagnostic.get("error")
        or (
            pipeline.get("error")
            if pipeline.get("quality") in {None, "", "error"}
            else ""
        )
        or ("fetcher timed out" if diagnostic.get("_timeout") else "")
    ).strip()
    raw = dimension.raw
    fetcher_id = dimension.fetcher_id
    if raw is not None:
        status = "available" if dimension.data and not error else "data_gap"
        source = str(raw.get("source") or f"uzi:{fetcher_id}").strip()
        return _Outcome(status, error, source, bool(raw.get("fallback")))
    missing = f"{fetcher_id}_missing_from_{lane}_collection"
    if dimension.bonus_key is not None:
        # Empty bonus lists and missing fields carry distinct meanings in legacy results.
        if dimension.bonus_value is None:
            error = error or missing
        status = "data_gap" if error else "available"
        source = str(
            diagnostic.get("source") or f"uzi:{lane}:top_level:{dimension.bonus_key}"
        )
        return _Outcome(status, error, source, bool(diagnostic.get("fallback")))
    return _Outcome("data_gap", missing, f"uzi:{lane}:missing:{fetcher_id}", True)


def _parse_source(
    diagnostic: Mapping[str, Any] | None,
    snapshot_type: str,
    fetcher_id: str,
    outcome: _Outcome,
    from_cache: bool,
) -> tuple[dict[str, object], list[object], dict[str, object]]:
    payload = diagnostic or {}
    actual = parse_record(payload.get("_source"))
    provider_id = actual.get("provider_id") or f"uzi_3_9_2.{fetcher_id}"
    source = {
        "skill": f"uzi_{snapshot_type}_snapshot_skill",
        "vendor": "UZI-Skill",
        "provider_id": provider_id,
        "source_id": outcome.source,
        "chain_position": 0,
        "dim": snapshot_type,
        "from_cache": from_cache,
        **actual,
    }
    trace = parse_values(payload.get("_source_trace"))
    trace.append(
        {
            "source_id": outcome.source,
            "provider_id": provider_id,
            "status": outcome.status,
            "fallback": outcome.fallback,
            **({"error_type": outcome.error.split(":", 1)[0]} if outcome.error else {}),
        }
    )
    return source, trace, parse_record(payload.get("field_sources"))


def _add_native_fields(
    facts: dict[str, object],
    snapshot_type: str,
    data: dict[str, object],
) -> None:
    if snapshot_type == "market":
        facts["market_overview"] = {
            "security_name": data.get("name"),
            "industry": data.get("industry"),
            "latest_bar": {
                "close": data.get("price"),
                "pct_change": data.get("change_pct"),
            },
            "valuation": {
                "pe_ttm": data.get("pe_ttm"),
                "pb": data.get("pb"),
                "market_cap": data.get("market_cap_raw") or data.get("market_cap"),
            },
        }
    elif snapshot_type == "fundamental":
        facts["financial_abstract"] = data
    elif snapshot_type == "kline":
        facts["history"] = data


def _evaluate_symbol(
    dimension: _Dimension,
    execution: _Execution,
    snapshot_type: str,
    symbol: str,
) -> tuple[_Outcome, list[str], list[str]]:
    outcome = _parse_outcome(dimension, execution["lane"])
    floor, gaps, reasons = parse_pipeline_quality(
        snapshot_type=snapshot_type,
        symbol=symbol,
        data=dimension.data,
        pipeline_meta=dimension.pipeline,
        error=outcome.error,
    )
    status = outcome.status
    if dimension.bonus_key and (
        dimension.bonus_value is None
        or (dimension.raw is not None and dimension.raw.get("_timeout"))
    ):
        status = "data_gap"
    if floor is not None:
        status = floor
    fallback = outcome.fallback or bool(execution["fallback_reason"])
    return _Outcome(status, outcome.error, outcome.source, fallback), gaps, reasons


def project_uzi_symbol_snapshot(
    *,
    query: str,
    requested_symbol: str,
    snapshot_type: str,
    symbol_result: Mapping[str, object],
) -> dict[str, object]:
    """Project one requested artifact, retaining absent, empty, and failed root values."""
    dimension = _Dimension.from_provider(symbol_result, snapshot_type)
    execution = _parse_execution(symbol_result.get("_uzi_execution"))
    symbol = str(
        symbol_result.get("full") or symbol_result.get("ticker") or requested_symbol
    )
    outcome, gaps, reasons = _evaluate_symbol(
        dimension, execution, snapshot_type, symbol
    )
    source, trace, field_sources = _parse_source(
        dimension.diagnostic,
        snapshot_type,
        dimension.fetcher_id,
        outcome,
        bool(dimension.pipeline.get("cached")),
    )
    facts: dict[str, object] = {
        **dimension.data,
        "availability": outcome.status,
        "_uzi_fetcher_id": dimension.fetcher_id,
        "_uzi_execution": execution,
        "_uzi_root_fields": _capture_fields(symbol_result, _ROOT_FIELDS),
        "_uzi_source_trace": trace,
        "_uzi_top_level_fields": _capture_fields(
            symbol_result, tuple(_BONUS_FIELDS.values())
        ),
    }
    if dimension.raw is not None:
        facts["_uzi_raw_result"] = dimension.raw
    _add_native_fields(facts, snapshot_type, dimension.data)
    retrieved_at = datetime.now(UTC).isoformat()
    available = outcome.status == "available"
    reason = (
        reasons[0]
        if reasons
        else (None if available else f"{dimension.fetcher_id}_data_missing")
    )
    return {
        "snapshot_type": snapshot_type,
        "symbol": requested_symbol,
        "sector": dimension.industry
        if snapshot_type in {"macro", "industry", "policy"}
        else None,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": outcome.status,
        "degraded": not available,
        "degrade_reason": outcome.error or reason,
        "degrade_reasons": reasons,
        "missing_fields": gaps or ([] if available else [snapshot_type]),
        "fallback_applied": outcome.fallback,
        "field_sources": field_sources,
        "source": source,
        "source_trace": trace,
    }


def build_fetch_options(
    fetcher_id: str,
    settings: Settings,
    research_profile: str | None,
) -> dict[str, object] | None:
    if fetcher_id == "6_fund_holders":
        counts = {"lite": 5, "medium": 20, "deep": 100}
        profile = (
            research_profile.strip().lower()
            if research_profile is not None
            else "medium"
        )
        return {"fund_stats_top_n": counts.get(profile, 20)}
    if fetcher_id == "19_contests":
        return {"cognitrade_xueqiu_policy": build_xueqiu_policy(settings)}
    return None


def build_xueqiu_policy(settings: Settings) -> dict[str, object]:
    allowlist = {
        str(item).strip().lower() for item in settings.sensitive_source_allowlist
    }
    enabled = (
        settings.sensitive_sources_enabled
        and "xueqiu" in allowlist
        and bool(settings.xueqiu_cookie)
    )
    return {"enabled": enabled, "cookie": settings.xueqiu_cookie if enabled else None}


@dataclass(frozen=True)
class FetchedDimension:
    snapshot: dict[str, object]
    target_symbol: str | None
    needs_recovery: bool


def _parse_recovery_request(snapshot_type: str, data: Mapping[str, Any]) -> bool:
    if snapshot_type == "market":
        return not positive_dimension_value(data.get("price"))
    if snapshot_type == "kline":
        rows = data.get("ohlcv") or data.get("bars") or data.get("candles_60d") or []
        return len(rows) < 260
    if snapshot_type == "valuation":
        return not valuation_has_core(data)
    if snapshot_type == "capital_flow":
        return "main_fund_flow_20d" in data and not parse_values(
            data.get("main_fund_flow_20d")
        )
    if snapshot_type == "governance":
        return ("pledge" in data or "insider_trades_1y" in data) and not isinstance(
            data.get("source_coverage"), dict
        )
    if snapshot_type == "lhb":
        return data.get("lhb_count_30d") == 0 and not parse_values(
            data.get("lhb_records")
        )
    return False


def parse_fetcher_snapshot(
    *,
    query: str,
    symbol: str | None,
    snapshot_type: str,
    industry: str | None,
    result: Mapping[str, Any],
) -> FetchedDimension:
    fetcher_id = UZI_FETCHER_BY_SNAPSHOT_TYPE[snapshot_type]
    data = _parse_dimension_data(result)
    error = str(result.get("error") or "").strip()
    status = "available" if data and not error else "data_gap"
    outcome = _Outcome(
        status,
        error,
        str(result.get("source") or f"uzi:{fetcher_id}").strip(),
        bool(result.get("fallback")),
    )
    source, trace, fields = _parse_source(
        result, snapshot_type, fetcher_id, outcome, False
    )
    facts: dict[str, object] = {
        **data,
        "availability": status,
        "_uzi_fetcher_id": fetcher_id,
        "_uzi_raw_result": result,
    }
    _add_native_fields(facts, snapshot_type, data)
    retrieved_at = datetime.now(UTC).isoformat()
    # Keep all dimensions on the requested entity even when individual providers omit the exchange suffix.
    target = str(symbol or result.get("ticker") or "").strip() or None
    snapshot: dict[str, object] = {
        "snapshot_type": snapshot_type,
        "symbol": target,
        "sector": industry
        if snapshot_type in {"macro", "industry", "policy"}
        else None,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": status,
        "degraded": status != "available",
        "degrade_reason": error or (None if data else f"{fetcher_id}_data_missing"),
        "missing_fields": [] if status == "available" else [snapshot_type],
        "fallback_applied": outcome.fallback,
        "field_sources": fields,
        "source": source,
        "source_trace": trace,
    }
    return FetchedDimension(
        snapshot, target, _parse_recovery_request(snapshot_type, data)
    )


@dataclass(frozen=True)
class _FailureSource:
    skill: str
    vendor: str
    provider_id: str
    source_id: str
    trace_id: str
    status: str
    error_type: str


def _build_gap_snapshot(
    *,
    query: str,
    symbol: str | None,
    snapshot_type: str,
    reason: str,
    facts: Mapping[str, object],
    source: _FailureSource,
    wave_timing: Mapping[str, object] | None,
) -> dict[str, object]:
    retrieved_at = datetime.now(UTC).isoformat()
    return {
        "snapshot_type": snapshot_type,
        "symbol": symbol,
        "query": query,
        "snapshot_date": retrieved_at[:10],
        "retrieved_at": retrieved_at,
        "facts": facts,
        "quality_status": "data_gap",
        "degraded": True,
        "degrade_reason": reason,
        "missing_fields": [snapshot_type],
        "fallback_applied": True,
        **({"wave_timing": wave_timing} if wave_timing is not None else {}),
        "source": {
            "skill": source.skill,
            "vendor": source.vendor,
            "provider_id": source.provider_id,
            "source_id": source.source_id,
            "chain_position": 0,
            "dim": snapshot_type,
            "from_cache": False,
        },
        "source_trace": [
            {
                "source_id": source.trace_id,
                "provider_id": source.provider_id,
                "status": source.status,
                "fallback": True,
                "error_type": source.error_type,
            }
        ],
    }


def build_timeout_snapshot(
    *,
    query: str,
    symbol: str,
    snapshot_type: str,
    timeout_seconds: float,
    reason: str | None,
) -> dict[str, object]:
    fetcher_id = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    reason = reason or f"fetcher timeout > {timeout_seconds:g}s"
    raw_result = {
        "ticker": symbol,
        "data": {},
        "_timeout": True,
        "fallback": True,
        "error": reason,
        "source": "timeout",
    }
    facts: dict[str, object] = {
        "availability": "data_gap",
        "_uzi_raw_result": raw_result,
    }
    if fetcher_id:
        facts["_uzi_fetcher_id"] = fetcher_id
    source = _FailureSource(
        skill=f"uzi_{snapshot_type}_snapshot_skill",
        vendor="UZI-Skill",
        provider_id=f"uzi_3_9_2.{fetcher_id}" if fetcher_id else snapshot_type,
        source_id="timeout",
        trace_id="timeout",
        status="data_gap",
        error_type="fetcher_wave_timeout",
    )
    return _build_gap_snapshot(
        query=query,
        symbol=symbol,
        snapshot_type=snapshot_type,
        reason=reason,
        facts=facts,
        source=source,
        wave_timing={
            "dimension": fetcher_id or snapshot_type,
            "symbol": symbol,
            "timed_out": True,
            "wave_timeout_seconds": float(timeout_seconds),
            "wave_deadline_remaining_s": 0.0,
        },
    )


def build_scoped_capital_snapshot(*, query: str, symbol: str) -> dict[str, object]:
    reason = "native universe scan skipped for scoped recovery"
    facts = {
        "availability": "data_gap",
        "_uzi_fetcher_id": "12_capital_flow",
        "_uzi_raw_result": {
            "ticker": symbol,
            "data": {},
            "fallback": True,
            "source": "scoped_recovery",
            "error": reason,
        },
    }
    source = _FailureSource(
        skill="uzi_capital_flow_snapshot_skill",
        vendor="UZI-Skill",
        provider_id="uzi_3_9_2.12_capital_flow",
        source_id="scoped_recovery",
        trace_id="uzi_3_9_2",
        status="skipped",
        error_type="ScopedRecovery",
    )
    return _build_gap_snapshot(
        query=query,
        symbol=symbol,
        snapshot_type="capital_flow",
        reason=reason,
        facts=facts,
        source=source,
        wave_timing=None,
    )


def build_fetcher_failure(
    *,
    query: str,
    symbol: str | None,
    snapshot_type: str,
    exc: Exception,
    symbol_route_failed: bool = False,
) -> dict[str, object]:
    """Represent one native fetcher crash without aborting sibling fetchers."""

    fetcher_id = UZI_FETCHER_BY_SNAPSHOT_TYPE.get(snapshot_type)
    status = classify_provider_exception(exc)
    # Provider boundaries expose the exception type and stable taxonomy only;
    # raw transport text may contain credentials or private upstream details.
    reason = f"{exc.__class__.__name__}: {status}"
    raw_result: dict[str, object] = {
        "ticker": symbol,
        "data": {},
        "fallback": True,
        "error": reason,
        "source": "lib.pipeline.collect"
        if symbol_route_failed
        else fetcher_id or snapshot_type,
    }
    facts = {
        **failure_facts(status),
        "availability": "data_gap",
        "_uzi_raw_result": raw_result,
    }
    if fetcher_id and not symbol_route_failed:
        facts["_uzi_fetcher_id"] = fetcher_id
    if symbol_route_failed:
        # Pinned versus/portfolio skip a symbol whose pipeline orchestration
        # failed (unless a complete report cache is available). Prevent host
        # recovery from rebuilding it dimension by dimension.
        facts["_uzi_symbol_route_failed"] = True
    provider_id = (
        "uzi_3_9_2.root_collection"
        if symbol_route_failed
        else f"uzi_3_9_2.{fetcher_id}"
        if fetcher_id
        else snapshot_type
    )
    source_id = (
        "root_symbol_route" if symbol_route_failed else fetcher_id or snapshot_type
    )
    source = _FailureSource(
        skill="uzi_root_collection"
        if symbol_route_failed
        else f"uzi_{snapshot_type}_snapshot_skill",
        vendor="UZI-Skill" if fetcher_id else "finance_ashare",
        provider_id=provider_id,
        source_id=source_id,
        trace_id=source_id,
        status=status,
        error_type=exc.__class__.__name__,
    )
    return _build_gap_snapshot(
        query=query,
        symbol=symbol,
        snapshot_type=snapshot_type,
        reason=reason,
        facts=facts,
        source=source,
        wave_timing=None,
    )


def bind_recovery_evidence(
    checked: dict[str, object],
    snapshot_type: str,
    as_of_date: date,
    cutoff_at: datetime | None,
) -> dict[str, object]:
    receipt = checked.get("historical_recovery_receipt")
    if isinstance(receipt, Mapping) and receipt.get("status") == "passed":
        return parse_point_in_time_snapshot(
            checked,
            snapshot_type=snapshot_type,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
        )
    return bind_historical_failure(checked, as_of_date=as_of_date, cutoff_at=cutoff_at)


class NativeFetchArguments(TypedDict):
    ticker: str
    industry: str | None
    dependencies: dict[str, dict[str, object]] | None
    options: dict[str, object] | None


class SnapshotSkill(Protocol):
    @property
    def run(self) -> Callable[..., dict[str, object]]: ...


def parse_skill_arguments(
    skill: SnapshotSkill,
    query: str,
    symbol: str,
    dependencies: dict[str, dict[str, object]] | None,
    as_of_date: date | None,
    cutoff_at: datetime | None,
) -> dict[str, object]:
    # Skill signatures differ. A live-only implementation cannot serve a
    # historical request, even if it could return a current snapshot.
    parameters = inspect.signature(skill.run).parameters
    arguments: dict[str, object] = {"query": query, "symbol": symbol}
    if "dependencies" in parameters:
        arguments["dependencies"] = dependencies or {}
    if as_of_date is not None and "as_of_date" in parameters:
        arguments["as_of_date"] = as_of_date
        if "cutoff_at" in parameters:
            arguments["cutoff_at"] = cutoff_at
    return arguments


def parse_basic_industry(
    dependencies: Mapping[str, Mapping[str, Any]] | None,
) -> str | None:
    if dependencies is None:
        return None
    basic = dependencies.get("0_basic")
    if not basic:
        return None
    data = basic.get("data")
    if not data:
        return None
    value = data.get("industry")
    if not value:
        return None
    return str(value).strip() or None
