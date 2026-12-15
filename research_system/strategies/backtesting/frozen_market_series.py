"""Database-only outcome prices for report-condition replay.

Outcome prices have their own cutoff and never enter a research Manifest.
This reader intentionally does not depend on any acquisition service.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import NotRequired, TypedDict, cast

from sqlalchemy import select
from sqlalchemy.engine import ScalarResult
from sqlalchemy.orm import Session

from research_system.common.timeutil import as_aware_utc, parse_optional_date
from research_system.contracts import KlineSnapshot
from research_system.market_data.contracts import cutoff_at_for_date
from research_system.market_data.dimension_contracts import get_dimension_contract
from research_system.market_data.ingestion import (
    query_proof_errors,
    snapshot_content_hash,
)
from research_system.market_data.models import MarketDataSeriesPoint, MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import (
    snapshot_pit_visibility_errors,
)
from research_system.strategies.backtesting.instruments import (
    AssetType,
    TradableInstrument,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.trading_calendar import trading_dates


@dataclass(frozen=True)
class _PriceWindow:
    start: date
    end: date
    sessions: list[date]
    cutoff: datetime


class _Rejected(TypedDict):
    snapshot_id: str
    reason: str
    errors: NotRequired[list[str]]
    dates: NotRequired[list[str]]


def _proof_errors(proof: object, name: str, count: int, window: _PriceWindow) -> list[str]:
    errors = []
    declaration = proof if isinstance(proof, dict) else None
    if (
        declaration is None
        or declaration.get("query_scope") != "field"
        or declaration.get("field") != name
    ):
        errors.append(
            f"{name}: no field-specific query proof; legacy dimension-wide success is insufficient"
        )
    errors.extend(query_proof_errors(proof, label=name, expected_count=count, require_zero=count == 0))
    bounds = declaration.get("query_window") if declaration is not None else None
    first = last = None
    if isinstance(bounds, dict):
        first = parse_optional_date(bounds.get("start"))
        last = parse_optional_date(bounds.get("end"))
    if first is None or last is None or first > window.start or last < window.sessions[-1]:
        errors.append(f"{name}: query proof does not cover requested price-basis interval")
    return errors


def _parse_dated_rows(values: list[object], window: _PriceWindow) -> list[dict[str, object]] | None:
    selected: list[dict[str, object]] = []
    for row in values:
        if isinstance(row, dict):
            day = parse_optional_date(row.get("date"))
            if day is not None:
                if window.start <= day <= window.end:
                    selected.append(dict(row))
                continue
        return None
    return selected


def _check_actions(snapshot: MarketDataSnapshot, window: _PriceWindow) -> _Rejected | None:
    # Empty adapter defaults cannot establish that no split or dividend occurred.
    errors: list[str] = []
    rows = {}
    raw_queries = snapshot.query_manifest_json.get("field_queries")
    queries = raw_queries if isinstance(raw_queries, dict) else None
    for name in ("corporate_actions", "adjustment_factors"):
        values = snapshot.payload_json.get(name)
        if not isinstance(values, list):
            errors.append(f"{name}: missing factual result")
            continue
        proof = queries.get(name) if queries is not None else None
        errors.extend(_proof_errors(proof, name, len(values), window))
        selected = _parse_dated_rows(values, window)
        if selected is None:
            errors.append(f"{name}: undated result cannot establish corporate-action coverage")
        else:
            rows[name] = selected
    if errors:
        return _Rejected(
            {
                "snapshot_id": snapshot.id,
                "reason": "corporate_action_coverage_unverified",
                "errors": errors,
            }
        )
    in_range_actions = rows["corporate_actions"]
    factors = rows["adjustment_factors"]
    try:
        factor_values = {float(cast(str | float, row["factor"])) for row in factors}
        factors_invalid = any(not math.isfinite(value) or value <= 0 for value in factor_values)
    except (KeyError, TypeError, ValueError):
        # Invalid factors reject this snapshot before trying an older candidate.
        factors_invalid = True
        factor_values = set()
    if factors_invalid:
        return _Rejected({"snapshot_id": snapshot.id, "reason": "adjustment_factor_invalid"})
    if len(factor_values) > 1:
        in_range_actions.append(
            {
                "type": "adjustment_factor_changed",
                "factors": sorted(factor_values),
            }
        )
    if in_range_actions:
        raise StrategyDomainError(
            "report_replay_corporate_actions_unsupported",
            "回测区间含公司行动，本版不以错误复权价格冒充准确回放",
            status_code=409,
            details={
                "snapshot_id": snapshot.id,
                "corporate_actions": in_range_actions,
            },
        )
    return None


def _verify_digest(snapshot: MarketDataSnapshot, series: list[MarketDataSeriesPoint]) -> None:
    digest = snapshot_content_hash(
        symbol=snapshot.symbol,
        market=snapshot.market,
        exchange_timezone=snapshot.exchange_timezone,
        dimension=snapshot.dimension,
        contract_version=snapshot.contract_version,
        as_of_date=snapshot.as_of_date,
        status=snapshot.status,
        evidence_grade=snapshot.evidence_grade,
        payload=snapshot.payload_json,
        effective_at=as_aware_utc(snapshot.effective_at),
        published_at=as_aware_utc(snapshot.published_at),
        source_version=snapshot.source_version,
        source_priority=snapshot.source_priority,
        query_manifest=snapshot.query_manifest_json,
        field_sources=dict(snapshot.field_sources_json),
        series_hashes=[point.content_hash for point in series],
    )
    if digest != snapshot.content_hash:
        raise StrategyDomainError(
            "market_snapshot_hash_mismatch",
            "数据中心行情快照内容校验失败",
            status_code=409,
            details={"snapshot_id": snapshot.id},
        )


def _parse_source(snapshot: MarketDataSnapshot, window: _PriceWindow) -> dict[str, object]:
    query = snapshot.query_manifest_json
    return {
        "provider": "market_data_center",
        "source_version": snapshot.source_version,
        "snapshot_id": snapshot.id,
        "snapshot_content_hash": snapshot.content_hash,
        "snapshot_as_of_date": snapshot.as_of_date.isoformat(),
        "published_at": as_aware_utc(snapshot.published_at).isoformat(),
        "observed_at": as_aware_utc(snapshot.observed_at).isoformat(),
        "outcome_cutoff_at": window.cutoff.isoformat(),
        "adjustment": "raw",
        "currency": "CNY",
        "price_unit": "per_share",
        "corporate_actions": [],
        "corporate_action_coverage": {
            "verified": True,
            "start": window.start.isoformat(),
            "end": window.sessions[-1].isoformat(),
        },
        "corporate_action_queries": {
            key: query["field_queries"][key] for key in ("corporate_actions", "adjustment_factors")
        },
        "source_query": query.get("source_queries") or query.get("coverage") or {},
    }


def _parse_price_coverage(snapshot: MarketDataSnapshot) -> dict[str, object]:
    return dict(snapshot.query_manifest_json.get("coverage") or {})


def _read_candidate(
    repository: MarketDataRepository, snapshot: MarketDataSnapshot, window: _PriceWindow
) -> tuple[list[dict[str, object]], dict[str, object]] | _Rejected:
    prices = cast(KlineSnapshot, get_dimension_contract("2_kline").read(snapshot.payload_json))
    coverage = _parse_price_coverage(snapshot)
    if not prices.uses_unadjusted_prices(coverage.get("ohlcv_adjustment")):
        return _Rejected({"snapshot_id": snapshot.id, "reason": "price_adjustment_unverified"})
    series = repository.list_snapshot_series_points(snapshot.id)
    errors = snapshot_pit_visibility_errors(repository, snapshot, window.cutoff, series_points=series)
    if snapshot.evidence_grade not in {"A", "B"}:
        errors.append("snapshot evidence is not grade A/B")
    if not repository.list_snapshot_evidence(snapshot.id):
        errors.append("snapshot has no retained evidence")
    if errors:
        return _Rejected(
            {"snapshot_id": snapshot.id, "reason": "outcome_cutoff_unverified", "errors": errors}
        )
    _verify_digest(snapshot, series)

    sessions = set(window.sessions)
    selected = []
    available: set[date] = set()
    for row in prices.execution_rows:
        day = parse_optional_date(row.get("date"))
        if day is not None and day in sessions:
            selected.append(dict(row))
            available.add(day)
    if any(day > snapshot.as_of_date for day in available):
        return _Rejected({"snapshot_id": snapshot.id, "reason": "price_postdates_snapshot_cutoff"})
    if not selected:
        return _Rejected({"snapshot_id": snapshot.id, "reason": "requested_range_missing"})
    missing = sorted(sessions - available)
    if missing:
        return _Rejected(
            {
                "snapshot_id": snapshot.id,
                "reason": "requested_sessions_missing",
                "dates": [day.isoformat() for day in missing],
            }
        )
    rejection = _check_actions(snapshot, window)
    if rejection is not None:
        return rejection
    return selected, _parse_source(snapshot, window)


def _collection_details(symbol: str, start_date: date, end_date: date) -> dict[str, object]:
    return {
        "suggested_collection": {
            "symbols": [symbol],
            "market": "CN_EQUITY",
            "dimensions": ["2_kline"],
            "start_date": end_date.isoformat(),
            "end_date": end_date.isoformat(),
            "mode": "missing_or_stale",
        },
        "required_price_range": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
    }


def _select_candidates(
    session: Session, symbol: str, code: str, as_of_date: date, cutoff: datetime
) -> ScalarResult[MarketDataSnapshot]:
    return session.scalars(
        select(MarketDataSnapshot)
        .where(
            MarketDataSnapshot.symbol.in_([symbol, code]),
            MarketDataSnapshot.market == "CN_EQUITY",
            MarketDataSnapshot.dimension == "2_kline",
            MarketDataSnapshot.as_of_date <= as_of_date,
            MarketDataSnapshot.published_at <= cutoff,
            MarketDataSnapshot.revoked_at.is_(None),
            MarketDataSnapshot.status.in_(["available", "partial"]),
        )
        .order_by(
            MarketDataSnapshot.as_of_date.desc(),
            MarketDataSnapshot.created_at.desc(),
        )
        .limit(100)
    )


def read_frozen_market_rows(
    database: StrategyDatabase | None,
    instrument: TradableInstrument,
    *,
    start_date: date,
    end_date: date,
    as_of_date: date,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    if instrument.asset_type != AssetType.STOCK or instrument.currency != "CNY":
        raise StrategyDomainError(
            "report_replay_instrument_unsupported",
            "报告条件回放仅支持人民币 A 股",
            status_code=409,
        )
    if end_date > as_of_date:
        raise StrategyDomainError("market_data_as_of_violation", "行情结束日期不能晚于行情截止日")
    if end_date < start_date:
        raise StrategyDomainError("market_data_range_invalid", "行情结束日期不能早于开始日期")
    symbol = f"{instrument.code}.{instrument.exchange}"
    details = _collection_details(symbol, start_date, end_date)
    sessions = trading_dates(start_date, end_date)
    if not sessions:
        raise StrategyDomainError(
            "market_data_range_has_no_sessions",
            "请求区间没有交易日",
            status_code=409,
            details=details,
        )
    if database is None:
        raise StrategyDomainError(
            "market_data_center_unavailable",
            "报告回放未绑定数据中心，不能隐式联网取行情",
            status_code=409,
            details=details,
        )
    cutoff = cutoff_at_for_date(as_of_date, "Asia/Shanghai")
    window = _PriceWindow(start_date, end_date, sessions, cutoff)
    rejected: list[_Rejected] = []
    with database.session() as session:
        repository = MarketDataRepository(session)
        candidates = _select_candidates(session, symbol, instrument.code, as_of_date, cutoff)
        for snapshot in candidates:
            result = _read_candidate(repository, snapshot, window)
            if isinstance(result, dict):
                rejected.append(result)
            else:
                return result
    details["rejected_snapshots"] = rejected
    raise StrategyDomainError(
        "market_history_missing_in_data_center",
        "数据中心缺少可回放的未复权行情，请先显式采集",
        status_code=409,
        details=details,
    )
