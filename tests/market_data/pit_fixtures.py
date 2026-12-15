"""Shared point-in-time market fixtures for both contract versions."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Literal, cast

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from research_system.market_data import (
    DIMENSION_IDS,
    BundlePublisher,
    DimensionRegistry,
    EvidenceGrade,
    EvidenceInput,
    MarketDataRepository,
    SeriesPointInput,
    SnapshotIngestInput,
    SnapshotIngestionService,
    SnapshotStatus,
    registry,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import Base

AS_OF = date(2026, 8, 20)
NOW = datetime(2026, 8, 20, 3, 0, tzinfo=UTC)
PUBLISHED = datetime(2026, 8, 20, 2, 0, tzinfo=UTC)
OBSERVED = datetime(2026, 8, 20, 2, 55, tzinfo=UTC)


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
        session.rollback()
    engine.dispose()


def put_fixture_value(payload: dict[str, object], path: str, value: object) -> None:
    current = payload
    parts = path.split(".")
    for part in parts[:-1]:
        current = cast(dict[str, object], current.setdefault(part, {}))
    current[parts[-1]] = value


def _get_path(payload: dict[str, object], path: str) -> object | None:
    current: object = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def fill_fixture_prices(dimension: str, payload: dict[str, object]) -> None:
    if dimension == "0_basic":
        payload.update(
            symbol="600519.SH",
            market="CN_EQUITY",
            industry="白酒",
            currency="CNY",
            price=100.0,
            market_cap=1_000_000.0,
            shares_outstanding=10_000.0,
            observed_at="2026-08-20T02:55:00Z",
        )
    elif dimension == "1_financials":
        payload["periods"] = [
            {"period": str(year), "revenue": year, "net_profit": year / 10}
            for year in range(2020, 2026)
        ]
    elif dimension == "2_kline":
        payload.update(
            ohlcv=[
                {
                    "date": (AS_OF - timedelta(days=offset)).isoformat(),
                    "open": 100,
                    "high": 102,
                    "low": 99,
                    "close": 101,
                    "volume": 10_000,
                }
                for offset in range(259, -1, -1)
            ],
            corporate_actions=[{"date": "2026-06-30", "type": "cash_dividend"}],
            adjustment_factors=[
                {
                    "date": (AS_OF - timedelta(days=offset)).isoformat(),
                    "factor": 1.0,
                }
                for offset in range(259, -1, -1)
            ],
        )


def fill_fixture_industry(dimension: str, payload: dict[str, object]) -> None:
    if dimension == "4_peers":
        payload["target"] = {"symbol": "600519.SH"}
        payload["peers"] = [
            {"symbol": f"peer-{index}", "currency": "CNY", "period": "2025"}
            for index in range(3)
        ]
        payload["classification_version"] = "fixture-industry-v1"
    elif dimension == "5_chain":
        payload.update(
            segments=[{"name": "fixture segment"}],
            upstream={"items": ["grain"]},
            downstream={"items": ["distribution"]},
            concentration={"customer": 0.1, "supplier": 0.2},
        )
    elif dimension == "6_research":
        payload["reports"] = [{"date": "2026-08-01", "source": "fixture"}]
        payload["query_status"] = {"status": "success"}
    elif dimension == "7_industry":
        payload.update(classification="fixture", cycle="growth")
    elif dimension == "8_materials":
        payload["exposure"] = {"core_material": "fixture"}
        payload["prices"] = [
            {"index": index, "price": 100 + index} for index in range(250)
        ]
    elif dimension == "9_futures":
        payload["contract_mapping"] = {"contract": "fixture"}
        payload["prices"] = [
            {"index": index, "price": 100 + index} for index in range(60)
        ]


def fill_fixture_valuation(dimension: str, payload: dict[str, object]) -> None:
    if dimension == "10_valuation":
        payload.update(
            pe=20.0,
            pb=5.0,
            history=[
                {"date": f"{year}-08-20", "pe": 20 + year - 2021}
                for year in range(2021, 2027)
            ],
            percentiles={"pe": 0.5, "pb": 0.5},
            industry_pe=18.0,
            denominators={"earnings": 50.0, "book_value": 200.0},
            shares_outstanding=10_000.0,
        )
    elif dimension == "11_governance":
        payload.update(
            controller={"name": "fixture controller"},
            pledges=[{"date": "2026-01-01", "ratio": 0.0}],
            ownership_changes=[{"date": "2026-02-01", "change": 1}],
            penalties=[{"date": "2026-03-01", "status": "none"}],
        )
    elif dimension == "12_capital_flow":
        payload.update(
            money_flow=[{"day": index, "value": index} for index in range(20)],
            northbound=[{"day": index, "value": index} for index in range(20)],
            margin=[{"day": index, "value": index} for index in range(20)],
            shareholder_counts=[{"period": index, "count": 1000} for index in range(8)],
            institutions=[{"quarter": index, "count": 10} for index in range(8)],
            events=[{"date": "2026-08-01", "type": "fixture"}],
        )


def fill_fixture_research(dimension: str, payload: dict[str, object]) -> None:
    if dimension == "15_events":
        payload["events"] = [{"date": "2026-08-01", "type": "notice"}]
        payload["query_status"] = {"status": "success"}
        payload["truncation"] = {"truncated": False}
    elif dimension == "16_lhb":
        payload["records"] = [{"date": "2026-08-01", "seat": "fixture"}]
        payload["query_status"] = {"status": "success"}
    elif dimension == "17_sentiment":
        payload["items"] = [{"date": "2026-08-01", "source": "fixture"}]
        payload["query_status"] = {"status": "success"}
    elif dimension == "18_trap":
        payload["signals"] = [
            {"id": index, "status": "not_hit", "evidence": "fixture"}
            for index in range(1, 9)
        ]
    elif dimension == "19_contests":
        payload["results"] = [{"date": "2026-08-01", "source": "fixture"}]
        payload["authorization_status"] = "authorized"
        payload["query_status"] = {"status": "success"}
    elif dimension == "14_moat":
        payload["factors"] = {"scale": 1, "network": 1}
    elif dimension == "6_fund_holders":
        holders = [{"rank": index, "fund": f"fund-{index}"} for index in range(1, 101)]
        payload.update(
            reporting_period="2026Q2",
            funds=holders,
            top_holders=holders,
            nav_history=[
                {"date": f"{year}-08-20", "return": year - 2021}
                for year in range(2021, 2027)
            ],
        )
    elif dimension == "similar_stocks":
        payload["classification_version"] = "fixture-industry-v1"
        payload["stocks"] = [
            {"symbol": f"peer-{index}", "price": 10, "pe": 20, "market_cap": 100}
            for index in range(4)
        ]


def fill_fixture_native(dimension: str, native_raw: dict[str, object]) -> None:
    if dimension == "0_basic":
        native_raw.update(
            name="贵州茅台",
            price=100.0,
            industry="白酒",
            market_cap=1_000_000.0,
            pe_ttm=20.0,
            pb=5.0,
        )
    elif dimension == "1_financials":
        native_raw.update(
            roe_history=[20, 21, 22],
            revenue_history=[100, 110, 120],
            net_profit_history=[20, 22, 24],
            financial_health={"status": "healthy"},
        )
    elif dimension == "2_kline":
        native_raw.update(stage="Stage 2", ma_align="bull", macd="positive")
    elif dimension == "10_valuation":
        native_raw.update(pe=20.0, pe_quantile=50, pb_quantile=60)
    elif dimension == "7_industry":
        native_raw["growth"] = "positive"
    elif dimension == "14_moat":
        native_raw["scores"] = {"total": 80}


def make_snapshot_payload(
    dimension: str, *, contract_registry: DimensionRegistry = registry
) -> dict[str, object]:
    contract = contract_registry.get(dimension)
    payload: dict[str, object] = {}
    for path in contract.required_fields:
        put_fixture_value(
            payload, path, [{"value": 1}] if path.split(".")[-1].endswith("s") else 1
        )
    fill_fixture_prices(dimension, payload)
    fill_fixture_industry(dimension, payload)
    fill_fixture_valuation(dimension, payload)
    fill_fixture_research(dimension, payload)
    native_raw: dict[str, object] = {"content": dimension}
    # Native validation reads retained raw data, not the normalized envelope.
    for key in registry.get(dimension).required_fields:
        native_raw[key] = payload.get(key, 1)
    fill_fixture_native(dimension, native_raw)
    payload["raw"] = native_raw
    payload["fixture_dimension"] = dimension
    return payload


def build_query_proof(
    path: str, count: int, *, window_days: int = 365
) -> dict[str, object]:
    source = f"fixture-{path}"
    return {
        "query_window": {
            "start": (AS_OF - timedelta(days=window_days)).isoformat(),
            "end": AS_OF.isoformat(),
        },
        "required_sources": [source],
        "sources": [{"source": source, "status": "success", "result_count": count}],
        "result_count": count,
    }


def build_query_manifest(
    dimension: str,
    payload: dict[str, object],
    *,
    contract_registry: DimensionRegistry = registry,
) -> dict[str, object]:
    contract = contract_registry.get(dimension)
    manifest: dict[str, object] = {}
    if dimension == "2_kline":
        manifest["coverage"] = {"ohlcv_adjustment": "unadjusted"}
    field_queries: dict[str, dict[str, object]] = {}
    for requirement in contract.field_query_requirements:
        value = _get_path(payload, requirement.path)
        if isinstance(value, (list, tuple, set, dict)):
            result_count = len(value)
        else:
            result_count = 1 if value is not None else 0
        field_queries[requirement.path] = build_query_proof(
            requirement.path,
            result_count,
            window_days=max(1, requirement.minimum_window_days),
        )
    if field_queries:
        manifest["field_queries"] = field_queries
    return manifest


def make_pit_evidence(
    dimension: str,
    *,
    count: int | None = None,
    grade: EvidenceGrade = EvidenceGrade.A,
    published_at: datetime = PUBLISHED,
    observed_at: datetime = OBSERVED,
    manual: bool = False,
    contract_registry: DimensionRegistry = registry,
) -> list[EvidenceInput]:
    required = (
        count
        if count is not None
        else contract_registry.get(dimension).min_evidence_count
    )
    return [
        EvidenceInput(
            provider=f"fixture-{dimension}-{index}",
            source_url=f"https://example.test/{dimension}/{index}",
            inline_content=f"immutable evidence {dimension} {index}",
            published_at=published_at,
            observed_at=observed_at,
            grade=grade,
            immutable_proof=grade == EvidenceGrade.B,
            is_manual=manual,
        )
        for index in range(required)
    ]


def make_snapshot_input(
    dimension: str,
    *,
    payload: dict[str, object] | None = None,
    status: SnapshotStatus = SnapshotStatus.AVAILABLE,
    evidence: list[EvidenceInput] | None = None,
    published_at: datetime = PUBLISHED,
    observed_at: datetime = OBSERVED,
    ingested_at: datetime = NOW,
    query_manifest: dict[str, object] | None = None,
    origin: Literal["provider", "manual", "derived"] = "provider",
    series_points: list[SeriesPointInput] | None = None,
    contract_registry: DimensionRegistry = registry,
) -> SnapshotIngestInput:
    resolved_payload = (
        make_snapshot_payload(dimension, contract_registry=contract_registry)
        if payload is None
        else payload
    )
    return SnapshotIngestInput(
        symbol="600519.SH",
        market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai",
        dimension=dimension,
        contract_version=contract_registry.contract_version,
        as_of_date=AS_OF,
        status=status,
        payload=resolved_payload,
        effective_at=published_at,
        published_at=published_at,
        observed_at=observed_at,
        ingested_at=ingested_at,
        source_version="fixture-v1",
        source_priority=10,
        origin=origin,
        query_manifest=(
            build_query_manifest(
                dimension, resolved_payload, contract_registry=contract_registry
            )
            if query_manifest is None
            else query_manifest
        ),
        field_sources={"$": "fixture evidence"},
        evidence=evidence
        if evidence is not None
        else make_pit_evidence(
            dimension,
            published_at=published_at,
            observed_at=observed_at,
            contract_registry=contract_registry,
        ),
        series_points=[] if series_points is None else series_points,
    )


def ingest_complete_set(
    session: Session,
) -> tuple[MarketDataRepository, SnapshotIngestionService]:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    for dimension in DIMENSION_IDS:
        ingestion.ingest(make_snapshot_input(dimension))
    return repository, ingestion


def seed_strict_bundle(database: StrategyDatabase, symbol: str = "600519.SH") -> date:
    """Seed one production-valid 22-slot Bundle for API integration tests."""

    normalized = str(symbol or "").strip().upper()
    if "." not in normalized and normalized.isdigit() and len(normalized) == 6:
        suffix = (
            "BJ"
            if normalized.startswith(("4", "8"))
            else ("SH" if normalized.startswith(("5", "6", "9")) else "SZ")
        )
        normalized = f"{normalized}.{suffix}"
    with database.session() as session:
        repository = MarketDataRepository(session)
        ingestion = SnapshotIngestionService(repository)
        for dimension in DIMENSION_IDS:
            value = make_snapshot_input(dimension)
            payload = dict(value.payload)
            if dimension == "0_basic":
                payload["symbol"] = normalized
            ingestion.ingest(
                value.model_copy(update={"symbol": normalized, "payload": payload})
            )
        BundlePublisher(repository).publish(
            symbol=normalized,
            market="CN_EQUITY",
            as_of_date=AS_OF,
            cutoff_at=NOW,
            published_by="api-test-fixture",
            now=NOW,
        )
    return AS_OF
