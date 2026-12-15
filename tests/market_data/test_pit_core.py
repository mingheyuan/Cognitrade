from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from research_system.common.timeutil import as_aware_utc
from research_system.market_data import (
    DIMENSION_IDS,
    EXPECTED_DIMENSION_COUNT,
    BundleIntegrityError,
    BundleMaterializer,
    BundlePublisher,
    EvidenceGrade,
    EvidenceInput,
    IncompleteBundleError,
    MarketDataConflict,
    MarketDataEvidence,
    MarketDataObservation,
    MarketDataRepository,
    MarketDataSnapshot,
    SeriesPointInput,
    SnapshotIngestInput,
    SnapshotIngestionService,
    SnapshotResolver,
    SnapshotStatus,
    cutoff_at_for_date,
    registry,
)
from research_system.market_data.bundles import bundle_manifest_hash
from research_system.market_data.dimension_contracts import registry_for_contract_version
from research_system.market_data.ingestion import snapshot_content_hash
from research_system.market_data.native_field_contracts import native_field_contracts
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataBundleItem,
    ReportDataManifest,
    ReportDataManifestItem,
)
from research_system.strategies.database import StrategyDatabase
from tests.market_data.pit_fixtures import (
    AS_OF,
    NOW,
    OBSERVED,
    PUBLISHED,
    build_query_proof,
    ingest_complete_set,
    make_pit_evidence,
    make_snapshot_input,
    make_snapshot_payload,
    put_fixture_value,
    seed_strict_bundle,
    session,
)

__all__ = ["seed_strict_bundle", "session"]

LEGACY_REGISTRY = registry_for_contract_version("uzi-3.9.4-b3665e8-v1")


def _legacy_payload(dimension: str) -> dict:
    return make_snapshot_payload(dimension, contract_registry=LEGACY_REGISTRY)


def _legacy_input(dimension: str, **kwargs) -> SnapshotIngestInput:
    return make_snapshot_input(dimension, contract_registry=LEGACY_REGISTRY, **kwargs)


def _legacy_ingestion(repository: MarketDataRepository) -> SnapshotIngestionService:
    return SnapshotIngestionService(repository, registry=LEGACY_REGISTRY)


def test_backend_registry_owns_exact_uzi_22_slot_order() -> None:
    assert EXPECTED_DIMENSION_COUNT == 22
    assert len(registry.contract_payload()["dimensions"]) == 22
    assert DIMENSION_IDS[:4] == ("0_basic", "1_financials", "2_kline", "3_macro")
    assert DIMENSION_IDS[-2:] == ("6_fund_holders", "similar_stocks")
    assert "20_valuation_models" not in DIMENSION_IDS
    assert [
        item["ordinal"] for item in registry.contract_payload()["dimensions"]
    ] == list(range(22))
    contracts = {
        item["dimension"]: item for item in registry.contract_payload()["dimensions"]
    }
    native = native_field_contracts()[0]
    for dimension, contract in contracts.items():
        assert contract["field_contract_basis"] == "native_uzi"
        assert contract["required_fields"] == list(native[dimension]["required"])
        assert contract["optional_fields"] == list(native[dimension]["optional"])
        for rule in (
            "item_count_requirements", "item_status_requirements",
            "field_query_requirements", "history_span_requirements",
            "coverage_value_requirements", "field_value_requirements",
        ):
            assert contract[rule] == []


def test_legacy_registry_keeps_frozen_shape_and_cardinality_rules() -> None:
    contracts = {
        item["dimension"]: item for item in LEGACY_REGISTRY.contract_payload()["dimensions"]
    }
    assert contracts["2_kline"]["item_count_requirements"][0]["minimum"] == 260
    assert contracts["18_trap"]["item_status_requirements"][0]["allowed_values"] == [
        "hit",
        "not_hit",
    ]
    for contract in LEGACY_REGISTRY:
        assert {rule.path for rule in contract.field_value_requirements} == set(
            contract.required_fields
        )


@pytest.mark.parametrize(
    "dimension",
    [
        "3_macro",
        "6_research",
        "11_governance",
        "13_policy",
        "15_events",
        "16_lhb",
        "17_sentiment",
        "19_contests",
    ],
)
def test_legacy_nonempty_bounded_collectors_still_require_complete_source_query_proof(
    session: Session, dimension: str
) -> None:
    row = _legacy_ingestion(MarketDataRepository(session)).ingest(
        _legacy_input(dimension, query_manifest={})
    )

    assert row.status == SnapshotStatus.DATA_GAP.value
    assert any("query proof object" in error for error in row.validation_json["errors"])


@pytest.mark.parametrize(
    ("dimension", "mutate_path", "invalid_value", "message"),
    [
        ("0_basic", "symbol", True, "field symbol must be"),
        ("0_basic", "price", True, "field price must be"),
        ("0_basic", "observed_at", "2026-08-20", "field observed_at must be"),
        ("1_financials", "periods.0.period", True, "periods[0].period"),
        ("2_kline", "ohlcv.0.close", "101", "ohlcv[0].close"),
        ("4_peers", "peers.0.currency", True, "peers[0].currency"),
        ("similar_stocks", "stocks.0.price", True, "stocks[0].price"),
    ],
)
def test_legacy_field_type_and_critical_row_rules_reject_truthy_placeholders(
    session: Session,
    dimension: str,
    mutate_path: str,
    invalid_value,
    message: str,
) -> None:
    payload = _legacy_payload(dimension)
    target = payload
    tokens = mutate_path.split(".")
    for token in tokens[:-1]:
        target = target[int(token)] if isinstance(target, list) else target[token]
    if isinstance(target, list):
        target[int(tokens[-1])] = invalid_value
    else:
        target[tokens[-1]] = invalid_value
    row = _legacy_ingestion(MarketDataRepository(session)).ingest(
        _legacy_input(dimension, payload=payload)
    )

    assert row.status == SnapshotStatus.DATA_GAP.value
    assert any(message in error for error in row.validation_json["errors"])


@pytest.mark.parametrize(
    ("dimension", "path", "replacement", "message"),
    [
        (
            "1_financials",
            "periods",
            [{"period": str(year)} for year in range(2021, 2026)],
            "at least 6",
        ),
        ("2_kline", "ohlcv", [{"date": "2026-08-20"}] * 259, "at least 260"),
        ("4_peers", "peers", [{"symbol": "a"}, {"symbol": "b"}], "at least 3"),
        ("8_materials", "prices", list(range(249)), "at least 250"),
        ("9_futures", "prices", list(range(59)), "at least 60"),
        ("12_capital_flow", "money_flow", list(range(19)), "at least 20"),
        ("12_capital_flow", "shareholder_counts", list(range(7)), "at least 8"),
        ("12_capital_flow", "institutions", list(range(7)), "at least 8"),
        (
            "18_trap",
            "signals",
            [{"id": index, "status": "not_hit"} for index in range(1, 8)],
            "exactly 8",
        ),
        ("6_fund_holders", "top_holders", list(range(99)), "at least 100"),
        ("similar_stocks", "stocks", list(range(3)), "exactly 4"),
    ],
)
def test_legacy_strict_cardinality_rules_reject_placeholder_collections(
    session: Session,
    dimension: str,
    path: str,
    replacement,
    message: str,
) -> None:
    payload = _legacy_payload(dimension)
    put_fixture_value(payload, path, replacement)
    row = _legacy_ingestion(MarketDataRepository(session)).ingest(
        _legacy_input(dimension, payload=payload)
    )

    assert row.status == SnapshotStatus.DATA_GAP.value
    assert any(message in error for error in row.validation_json["errors"])


def test_legacy_financials_accept_short_listing_history_only_with_explicit_complete_claim(
    session: Session,
) -> None:
    payload = _legacy_payload("1_financials")
    payload["periods"] = payload["periods"][:3]
    valid_claim = {
        "coverage": {
            "financials_all_public_periods": {
                "complete": True,
                "result_count": 3,
                "basis": "issuer listing history",
            }
        }
    }
    service = _legacy_ingestion(MarketDataRepository(session))

    accepted = service.ingest(
        _legacy_input("1_financials", payload=payload, query_manifest=valid_claim)
    )
    assert accepted.status == SnapshotStatus.AVAILABLE.value

    rejected = service.ingest(
        _legacy_input(
            "1_financials",
            payload=payload,
            query_manifest={
                "coverage": {
                    "financials_all_public_periods": {
                        "complete": True,
                        "result_count": 3,
                    }
                }
            },
        )
    )
    assert rejected.status == SnapshotStatus.DATA_GAP.value


def test_legacy_kline_requires_unadjusted_claim_and_independent_query_proofs(
    session: Session,
) -> None:
    payload = _legacy_payload("2_kline")
    payload["corporate_actions"] = []
    payload["adjustment_factors"] = []
    proven_empty = {
        "coverage": {"ohlcv_adjustment": "unadjusted"},
        "field_queries": {
            "corporate_actions": build_query_proof("corporate-actions", 0),
            "adjustment_factors": build_query_proof("adjustment-factors", 0),
        },
    }
    service = _legacy_ingestion(MarketDataRepository(session))

    accepted = service.ingest(
        _legacy_input("2_kline", payload=payload, query_manifest=proven_empty)
    )
    assert accepted.status == SnapshotStatus.AVAILABLE.value

    missing_proof = service.ingest(
        _legacy_input(
            "2_kline",
            payload=payload,
            query_manifest={"coverage": {"ohlcv_adjustment": "qfq"}},
        )
    )
    assert missing_proof.status == SnapshotStatus.DATA_GAP.value
    assert any(
        "query proof" in error or "ohlcv_adjustment" in error
        for error in missing_proof.validation_json["errors"]
    )


def test_legacy_capital_flow_allows_zero_subfield_only_with_bounded_success_proof(
    session: Session,
) -> None:
    payload = _legacy_payload("12_capital_flow")
    payload["northbound"] = []
    payload["events"] = []
    manifest = {
        "field_queries": {
            "northbound": build_query_proof("northbound", 0, window_days=20),
            "events": build_query_proof("events", 0, window_days=365),
        }
    }
    service = _legacy_ingestion(MarketDataRepository(session))

    accepted = service.ingest(
        _legacy_input("12_capital_flow", payload=payload, query_manifest=manifest)
    )
    assert accepted.status == SnapshotStatus.AVAILABLE.value

    manifest["field_queries"]["northbound"]["sources"][0]["status"] = "timeout"
    rejected = service.ingest(
        _legacy_input("12_capital_flow", payload=payload, query_manifest=manifest)
    )
    assert rejected.status == SnapshotStatus.DATA_GAP.value
    assert any(
        "did not succeed" in error for error in rejected.validation_json["errors"]
    )


def test_legacy_trap_requires_exactly_eight_resolved_unique_signals(session: Session) -> None:
    payload = _legacy_payload("18_trap")
    payload["signals"][3]["status"] = "insufficient"
    payload["signals"][7]["id"] = 1

    row = _legacy_ingestion(MarketDataRepository(session)).ingest(
        _legacy_input("18_trap", payload=payload)
    )

    assert row.status == SnapshotStatus.DATA_GAP.value
    errors = " ".join(row.validation_json["errors"])
    assert "hit, not_hit" in errors
    assert "duplicate signal IDs" in errors


def test_legacy_fund_holder_nav_history_must_cover_five_years(session: Session) -> None:
    payload = _legacy_payload("6_fund_holders")
    payload["nav_history"] = [
        {"date": f"{year}-08-20", "return": year - 2023} for year in range(2023, 2027)
    ]

    row = _legacy_ingestion(MarketDataRepository(session)).ingest(
        _legacy_input("6_fund_holders", payload=payload)
    )

    assert row.status == SnapshotStatus.DATA_GAP.value
    assert any("1825 days" in error for error in row.validation_json["errors"])


def test_ingestion_deduplicates_immutable_content_but_appends_observations(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    first = ingestion.ingest(make_snapshot_input("0_basic"))
    second = ingestion.ingest(make_snapshot_input("0_basic"))

    assert second.id == first.id
    assert len(repository.list_observations(first.id)) == 2
    assert session.scalar(select(func.count()).select_from(MarketDataObservation)) == 2

    changed_payload = make_snapshot_payload("0_basic")
    changed_payload["price"] = 1688.0
    changed = ingestion.ingest(make_snapshot_input("0_basic", payload=changed_payload))
    assert changed.id != first.id
    assert changed.content_hash != first.content_hash


def test_identical_payload_on_another_logical_day_creates_another_pit_snapshot(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    base = make_snapshot_input("0_basic")
    first = ingestion.ingest(base)
    next_day = ingestion.ingest(
        base.model_copy(update={"as_of_date": AS_OF + timedelta(days=1)})
    )
    assert next_day.id != first.id
    assert next_day.content_hash != first.content_hash
    assert next_day.as_of_date == AS_OF + timedelta(days=1)


def test_resolver_never_reuses_a_snapshot_across_logical_days(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    first = ingestion.ingest(make_snapshot_input("0_basic"))

    missing_next_day = SnapshotResolver(repository).coverage(
        "600519.SH",
        "CN_EQUITY",
        AS_OF + timedelta(days=1),
        now=NOW + timedelta(days=1),
    )
    basic = next(
        item for item in missing_next_day.dimensions if item.dimension == "0_basic"
    )
    assert basic.snapshot_id is None
    assert basic.reason == "UZI 维度结果缺失"

    next_day = ingestion.ingest(
        make_snapshot_input("0_basic").model_copy(
            update={
                "as_of_date": AS_OF + timedelta(days=1),
                "effective_at": PUBLISHED + timedelta(days=1),
                "published_at": PUBLISHED + timedelta(days=1),
                "observed_at": OBSERVED + timedelta(days=1),
                "ingested_at": NOW + timedelta(days=1),
                "evidence": make_pit_evidence(
                    "0_basic",
                    published_at=PUBLISHED + timedelta(days=1),
                    observed_at=OBSERVED + timedelta(days=1),
                ),
            }
        )
    )
    resolved_first = SnapshotResolver(repository).resolve_snapshot(
        symbol="600519.SH",
        market="CN_EQUITY",
        dimension="0_basic",
        as_of_date=AS_OF,
        now=NOW,
    )
    resolved_next = SnapshotResolver(repository).resolve_snapshot(
        symbol="600519.SH",
        market="CN_EQUITY",
        dimension="0_basic",
        as_of_date=AS_OF + timedelta(days=1),
        now=NOW + timedelta(days=1),
    )
    assert resolved_first is not None and resolved_first.id == first.id
    assert resolved_next is not None and resolved_next.id == next_day.id


def test_future_or_grade_c_inputs_are_persisted_as_data_gaps(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    safe_row = ingestion.ingest(make_snapshot_input("0_basic"))
    future = datetime(2026, 8, 20, 16, 1, tzinfo=timezone.utc)
    future_row = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            published_at=future,
            observed_at=future,
            ingested_at=future + timedelta(minutes=1),
        )
    )
    assert future_row.status == SnapshotStatus.DATA_GAP.value
    assert any("cutoff" in error for error in future_row.validation_json["errors"])

    c_row = ingestion.ingest(
        make_snapshot_input(
            "1_financials", evidence=make_pit_evidence("1_financials", grade=EvidenceGrade.C)
        )
    )
    assert c_row.status == SnapshotStatus.DATA_GAP.value
    assert c_row.evidence_grade == EvidenceGrade.C.value

    visible_rows = repository.list_snapshots(
        symbol="600519.SH",
        market="CN_EQUITY",
        dimension="0_basic",
        as_of_date=AS_OF,
        cutoff_at=cutoff_at_for_date(AS_OF, "Asia/Shanghai"),
        include_revoked=True,
    )
    assert [row.id for row in visible_rows] == [safe_row.id]

    coverage = SnapshotResolver(repository).coverage(
        "600519.SH", "CN_EQUITY", AS_OF, now=NOW
    )
    basic = next(item for item in coverage.dimensions if item.dimension == "0_basic")
    assert basic.snapshot_id == safe_row.id
    assert basic.eligible is True
    assert basic.audit_eligible is True

    financials = next(
        item for item in coverage.dimensions if item.dimension == "1_financials"
    )
    assert financials.snapshot_id == c_row.id
    assert financials.eligible is True
    assert financials.audit_eligible is False
    assert financials.audit_reason and "grade C" in financials.audit_reason


def test_future_only_uzi_snapshot_cannot_form_a_bundle(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    for dimension in DIMENSION_IDS[1:]:
        ingestion.ingest(make_snapshot_input(dimension))

    future = datetime(2026, 8, 20, 16, 1, tzinfo=timezone.utc)
    future_row = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            published_at=future,
            observed_at=future,
            ingested_at=future + timedelta(minutes=1),
        )
    )
    assert future_row.status == SnapshotStatus.DATA_GAP.value

    coverage = SnapshotResolver(repository).coverage(
        "600519.SH",
        "CN_EQUITY",
        AS_OF,
        now=future + timedelta(minutes=1),
    )
    basic = coverage.dimensions[0]
    assert basic.snapshot_id is None
    assert basic.eligible is False
    assert coverage.structurally_complete is False

    with pytest.raises(IncompleteBundleError) as captured:
        BundlePublisher(repository).publish(
            symbol="600519.SH",
            market="CN_EQUITY",
            as_of_date=AS_OF,
            now=future + timedelta(minutes=1),
        )
    assert "0_basic" in captured.value.missing_dimensions


def test_resolver_skips_snapshot_not_observable_by_cutoff(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    safe_row = ingestion.ingest(make_snapshot_input("0_basic"))
    observed_after_cutoff = cutoff_at_for_date(
        AS_OF, "Asia/Shanghai"
    ) + timedelta(minutes=1)
    unsafe_row = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            published_at=PUBLISHED,
            observed_at=observed_after_cutoff,
            ingested_at=observed_after_cutoff + timedelta(minutes=1),
        )
    )
    assert unsafe_row.status == SnapshotStatus.DATA_GAP.value
    assert {
        row.id
        for row in repository.list_snapshots(
            symbol="600519.SH",
            market="CN_EQUITY",
            dimension="0_basic",
            as_of_date=AS_OF,
            cutoff_at=cutoff_at_for_date(AS_OF, "Asia/Shanghai"),
            include_revoked=True,
        )
    } == {safe_row.id, unsafe_row.id}

    basic = SnapshotResolver(repository).coverage(
        "600519.SH",
        "CN_EQUITY",
        AS_OF,
        now=observed_after_cutoff + timedelta(minutes=1),
    ).dimensions[0]
    assert basic.snapshot_id == safe_row.id
    assert basic.eligible is True


def test_materializer_rejects_legacy_uzi_bundle_crossing_pit_cutoff(
    session: Session,
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        now=NOW,
    )
    basic_item = repository.list_bundle_items(bundle.id)[0]
    future = cutoff_at_for_date(AS_OF, "Asia/Shanghai") + timedelta(minutes=1)
    session.execute(
        update(MarketDataSnapshot)
        .where(MarketDataSnapshot.id == basic_item.snapshot_id)
        .values(published_at=future, observed_at=future)
        .execution_options(synchronize_session=False)
    )
    session.flush()
    session.expire_all()

    with pytest.raises(BundleIntegrityError, match="PIT cutoff"):
        BundleMaterializer(repository).materialize(bundle.id)


@pytest.mark.parametrize(
    "pit_manifest",
    [
        {"pit_safe": False},
        {
            "pit_safe": True,
            "pit_mode": "live_observation",
            "requested_as_of_date": AS_OF.isoformat(),
            "observed_local_date": "2026-08-22",
        },
    ],
)
def test_resolver_rejects_explicit_pit_violations_even_with_bounded_timestamps(
    session: Session, pit_manifest: dict,
) -> None:
    repository = MarketDataRepository(session)
    row = SnapshotIngestionService(repository).ingest(
        make_snapshot_input("0_basic", query_manifest=pit_manifest)
    )
    assert as_aware_utc(row.observed_at) < cutoff_at_for_date(AS_OF, "Asia/Shanghai")
    basic = SnapshotResolver(repository).coverage(
        "600519.SH", "CN_EQUITY", AS_OF, now=NOW,
    ).dimensions[0]
    assert basic.snapshot_id is None
    assert basic.eligible is False


@pytest.mark.parametrize("pit_safe", [True, False])
def test_historical_gap_fallback_cannot_bypass_explicit_pit_rejection(
    session: Session, pit_safe: bool,
) -> None:
    from research_system.market_data.uzi_adapter import UziSnapshotAdapter

    repository = MarketDataRepository(session)
    gap = UziSnapshotAdapter().disclosed_gap(
        symbol="600519.SH", market="CN_EQUITY", exchange_timezone="Asia/Shanghai",
        dimension="19_contests", as_of_date=AS_OF,
        reason_code="historical_archive_unavailable", message="没有目标日期归档",
    )
    gap = gap.model_copy(update={
        "query_manifest": {**gap.query_manifest, "pit_safe": pit_safe},
    })
    row = SnapshotIngestionService(repository).ingest(gap)
    contest = next(
        item
        for item in SnapshotResolver(repository).coverage(
            "600519.SH", "CN_EQUITY", AS_OF, now=gap.observed_at,
        ).dimensions
        if item.dimension == "19_contests"
    )
    assert contest.snapshot_id == (row.id if pit_safe else None)


@pytest.mark.parametrize(
    "projection_version", ["legacy-v1", "uzi-dim-result-v2", "uzi-dim-result-v3"]
)
def test_materializer_rejects_explicit_pit_flag_before_any_projection(
    session: Session, projection_version: str,
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW,
    )
    basic_item = repository.list_bundle_items(bundle.id)[0]
    # Model an old persisted Bundle whose snapshot already declares rejection;
    # the safety failure must precede projection, not be softened into a gap.
    session.execute(
        update(MarketDataSnapshot)
        .where(MarketDataSnapshot.id == basic_item.snapshot_id)
        .values(query_manifest_json={"pit_safe": False})
        .execution_options(synchronize_session=False)
    )
    session.flush()
    session.expire_all()
    with pytest.raises(BundleIntegrityError, match="explicitly marked PIT unsafe"):
        BundleMaterializer(repository).materialize(
            bundle.id, projection_version=projection_version,
        )


def test_pit_collection_date_does_not_require_a_same_day_market_bar(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    row = SnapshotIngestionService(repository).ingest(
        make_snapshot_input("0_basic", query_manifest={
            "pit_safe": True,
            "pit_mode": "live_observation",
            "requested_as_of_date": AS_OF.isoformat(),
            "observed_local_date": AS_OF.isoformat(),
            "latest_trading_date": "2026-08-19",
        })
    )
    basic = SnapshotResolver(repository).coverage(
        "600519.SH", "CN_EQUITY", AS_OF, now=NOW,
    ).dimensions[0]
    assert basic.snapshot_id == row.id


@pytest.mark.parametrize("pit_safe", [True, False])
def test_historical_reconstruction_still_needs_proof_and_no_explicit_rejection(
    session: Session, pit_safe: bool,
) -> None:
    repository = MarketDataRepository(session)
    reconstructed_at = datetime(2026, 8, 22, 1, tzinfo=timezone.utc)
    row = SnapshotIngestionService(repository).ingest(
        make_snapshot_input(
            "0_basic",
            observed_at=reconstructed_at,
            ingested_at=reconstructed_at + timedelta(minutes=1),
            query_manifest={
                "pit_safe": pit_safe,
                "pit_mode": "historical_reconstruction",
                "requested_as_of_date": AS_OF.isoformat(),
                "observed_local_date": "2026-08-22",
            },
            evidence=make_pit_evidence(
                "0_basic", grade=EvidenceGrade.B, published_at=PUBLISHED,
                observed_at=reconstructed_at, manual=True,
            ),
            origin="manual",
        )
    )
    basic = SnapshotResolver(repository).coverage(
        "600519.SH", "CN_EQUITY", AS_OF,
        now=reconstructed_at + timedelta(minutes=1),
    ).dimensions[0]
    assert basic.snapshot_id == (row.id if pit_safe else None)


def test_grade_b_reconstruction_is_eligible_only_with_immutable_proof(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    reconstructed_at = datetime(2026, 8, 22, 1, tzinfo=timezone.utc)
    unverified = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            observed_at=reconstructed_at,
            ingested_at=reconstructed_at + timedelta(minutes=1),
            evidence=make_pit_evidence(
                "0_basic",
                grade=EvidenceGrade.C,
                published_at=PUBLISHED,
                observed_at=reconstructed_at,
                manual=True,
            ),
            origin="manual",
        )
    )
    assert unverified.status == SnapshotStatus.DATA_GAP.value
    row = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            observed_at=reconstructed_at,
            ingested_at=reconstructed_at + timedelta(minutes=1),
            evidence=make_pit_evidence(
                "0_basic",
                grade=EvidenceGrade.B,
                published_at=PUBLISHED,
                observed_at=reconstructed_at,
                manual=True,
            ),
            origin="manual",
        )
    )
    assert row.status == SnapshotStatus.AVAILABLE.value
    assert row.evidence_grade == EvidenceGrade.B.value
    assert session.scalar(select(func.count()).select_from(MarketDataEvidence)) == 2
    basic = (
        SnapshotResolver(repository)
        .coverage(
            "600519.SH",
            "CN_EQUITY",
            AS_OF,
            now=datetime(2026, 8, 25, tzinfo=timezone.utc),
        )
        .dimensions[0]
    )
    assert basic.eligible is True

    with pytest.raises(ValueError, match="immutable_proof"):
        EvidenceInput(
            provider="manual",
            source_url="https://example.test/proof",
            published_at=PUBLISHED,
            observed_at=reconstructed_at,
            grade=EvidenceGrade.B,
            immutable_proof=False,
            is_manual=True,
        )


def test_valid_reconstruction_is_not_poisoned_by_legacy_late_a_evidence(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    reconstructed_at = datetime(2026, 8, 22, 1, tzinfo=timezone.utc)
    row = ingestion.ingest(
        make_snapshot_input(
            "0_basic",
            observed_at=reconstructed_at,
            ingested_at=reconstructed_at + timedelta(minutes=1),
            evidence=make_pit_evidence(
                "0_basic",
                grade=EvidenceGrade.B,
                published_at=PUBLISHED,
                observed_at=reconstructed_at,
                manual=True,
            ),
            origin="manual",
        )
    )
    legacy = repository.add_evidence(
        MarketDataEvidence(
            evidence_key="legacy-late-grade-a",
            provider="official-archive",
            source_url="https://example.test/archive",
            source_kind="official_disclosure",
            content_hash="e" * 64,
            published_at=PUBLISHED,
            observed_at=reconstructed_at,
            grade=EvidenceGrade.A.value,
            immutable_proof=True,
        )
    )
    repository.add_snapshot_evidence(snapshot_id=row.id, evidence_id=legacy.id)

    basic = (
        SnapshotResolver(repository)
        .coverage(
            "600519.SH",
            "CN_EQUITY",
            AS_OF,
            now=datetime(2026, 8, 25, tzinfo=timezone.utc),
        )
        .dimensions[0]
    )

    assert basic.snapshot_id == row.id
    assert basic.eligible is True


def test_verified_empty_requires_bounded_success_not_timeout(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    query_manifest = {
        "query_window": {"start": "2026-07-21", "end": "2026-08-20"},
        "required_sources": ["official-lhb"],
        "sources": [{"source": "official-lhb", "status": "success", "result_count": 0}],
        "result_count": 0,
    }
    empty = ingestion.ingest(
        make_snapshot_input(
            "16_lhb",
            payload={},
            status=SnapshotStatus.VERIFIED_EMPTY,
            query_manifest=query_manifest,
        )
    )
    assert empty.status == SnapshotStatus.VERIFIED_EMPTY.value

    timed_out = {
        **query_manifest,
        "sources": [{"source": "official-lhb", "status": "timeout"}],
    }
    gap = ingestion.ingest(
        make_snapshot_input(
            "16_lhb",
            payload={},
            status=SnapshotStatus.VERIFIED_EMPTY,
            query_manifest=timed_out,
        )
    )
    assert gap.status == SnapshotStatus.DATA_GAP.value
    assert any("did not succeed" in error for error in gap.validation_json["errors"])

    too_short = {
        **query_manifest,
        "query_window": {"start": "2026-07-22", "end": "2026-08-20"},
    }
    short_window = ingestion.ingest(
        make_snapshot_input(
            "16_lhb",
            payload={},
            status=SnapshotStatus.VERIFIED_EMPTY,
            query_manifest=too_short,
        )
    )
    # The native registry has no application-added 30-day minimum. Successful
    # bounded zero proof remains mandatory, as exercised by the timeout above.
    assert short_window.status == SnapshotStatus.VERIFIED_EMPTY.value

    legacy_short_window = _legacy_ingestion(repository).ingest(
        _legacy_input(
            "16_lhb", payload={}, status=SnapshotStatus.VERIFIED_EMPTY,
            query_manifest=too_short,
        )
    )
    assert legacy_short_window.status == SnapshotStatus.DATA_GAP.value
    assert any(
        "at least 30" in error for error in legacy_short_window.validation_json["errors"]
    )


def test_legacy_bounded_zero_collector_must_use_verified_empty_status(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = _legacy_ingestion(repository)
    manifest = {
        "query_window": {"start": "2025-08-20", "end": "2026-08-20"},
        "required_sources": ["fixed-research-source"],
        "sources": [
            {
                "source": "fixed-research-source",
                "status": "success",
                "result_count": 0,
            }
        ],
        "result_count": 0,
    }
    available_payload = _legacy_payload("6_research")
    available_payload["reports"] = []
    disguised_empty = ingestion.ingest(
        _legacy_input(
            "6_research",
            payload=available_payload,
            status=SnapshotStatus.AVAILABLE,
            query_manifest=manifest,
        )
    )
    assert disguised_empty.status == SnapshotStatus.DATA_GAP.value
    assert any(
        "use verified_empty" in error
        for error in disguised_empty.validation_json["errors"]
    )

    explicit_empty = ingestion.ingest(
        _legacy_input(
            "6_research",
            payload={},
            status=SnapshotStatus.VERIFIED_EMPTY,
            query_manifest=manifest,
        )
    )
    assert explicit_empty.status == SnapshotStatus.VERIFIED_EMPTY.value


def test_coverage_publish_and_materialize_freeze_all_22_slots(session: Session) -> None:
    repository, _ = ingest_complete_set(session)
    resolver = SnapshotResolver(repository)
    coverage = resolver.coverage("600519.SH", "CN_EQUITY", AS_OF, now=NOW)
    assert coverage.structurally_complete is True
    assert coverage.report_ready is True
    assert coverage.ready_dimension_count == 22
    assert coverage.available_count == 22

    stale = resolver.coverage(
        "600519.SH",
        "CN_EQUITY",
        AS_OF,
        now=datetime(2026, 8, 20, 15, 30, tzinfo=timezone.utc),
    )
    assert stale.structurally_complete is True
    assert stale.report_ready is True
    assert stale.audit_ready is False
    assert stale.stale_count > 0

    publisher = BundlePublisher(repository, resolver=resolver)
    bundle = publisher.publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        published_by="tester",
        now=NOW,
    )
    duplicate = publisher.publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        published_by="tester",
        now=NOW,
    )
    assert duplicate.id == bundle.id

    materialized = BundleMaterializer(repository).materialize(bundle.id)
    assert len(materialized.snapshots) == 22
    assert [row["dimension_id"] for row in materialized.snapshots] == list(
        DIMENSION_IDS
    )
    assert all(
        row["content_hash"] and row["evidence_grade"] == "A"
        for row in materialized.snapshots
    )
    assert all(
        row["availability_status"] == "available" for row in materialized.snapshots
    )
    assert materialized.manifest_hash == bundle.manifest_hash


def test_concurrent_bundle_publish_is_idempotent_and_revision_is_scope_unique(
    tmp_path,
) -> None:
    database = StrategyDatabase(f"sqlite:///{tmp_path / 'bundle-race.sqlite3'}")
    database.create_schema()
    try:
        with database.session() as seed_session:
            ingest_complete_set(seed_session)

        cutoffs = [NOW, NOW + timedelta(minutes=1)] * 3
        barrier = Barrier(len(cutoffs))

        def publish(cutoff: datetime) -> tuple[str, int, str]:
            with database.session() as worker_session:
                barrier.wait(timeout=5)
                bundle = BundlePublisher(MarketDataRepository(worker_session)).publish(
                    symbol="600519.SH",
                    market="CN_EQUITY",
                    as_of_date=AS_OF,
                    cutoff_at=cutoff,
                    published_by="concurrency-test",
                    now=NOW + timedelta(minutes=2),
                )
                return bundle.id, bundle.revision, bundle.manifest_hash

        with ThreadPoolExecutor(max_workers=len(cutoffs)) as executor:
            results = list(executor.map(publish, cutoffs))

        assert len({manifest_hash for _, _, manifest_hash in results}) == 2
        assert len({bundle_id for bundle_id, _, _ in results}) == 2
        assert {revision for _, revision, _ in results} == {1, 2}
        with database.session() as verify_session:
            bundles = list(
                verify_session.scalars(
                    select(MarketDataBundle).order_by(MarketDataBundle.revision)
                )
            )
            assert [bundle.revision for bundle in bundles] == [1, 2]
    finally:
        database.close()


def test_snapshot_revoke_racing_publish_cannot_leave_a_published_reference(
    tmp_path,
) -> None:
    database = StrategyDatabase(f"sqlite:///{tmp_path / 'revoke-race.sqlite3'}")
    database.create_schema()
    plan_ready = Event()
    release_publish = Event()
    revoke_started = Event()
    try:
        with database.session() as seed_session:
            repository, _ = ingest_complete_set(seed_session)
            snapshot_id = repository.list_snapshots(
                symbol="600519.SH",
                market="CN_EQUITY",
                dimension="0_basic",
                as_of_date=AS_OF,
            )[0].id

        class PausingResolver(SnapshotResolver):
            def coverage(self, *args, **kwargs):
                result = super().coverage(*args, **kwargs)
                plan_ready.set()
                assert release_publish.wait(timeout=5)
                return result

        def publish() -> str:
            with database.session() as worker_session:
                repository = MarketDataRepository(worker_session)
                bundle = BundlePublisher(
                    repository,
                    resolver=PausingResolver(repository),
                ).publish(
                    symbol="600519.SH",
                    market="CN_EQUITY",
                    as_of_date=AS_OF,
                    published_by="race-test",
                    now=NOW,
                )
                return bundle.id

        def revoke() -> None:
            revoke_started.set()
            with database.session() as worker_session:
                MarketDataRepository(worker_session).revoke_snapshot(
                    snapshot_id,
                    reason="race correction",
                    revoked_by="race-test",
                    revoked_at=NOW + timedelta(minutes=1),
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            publish_future = executor.submit(publish)
            assert plan_ready.wait(timeout=5)
            revoke_future = executor.submit(revoke)
            assert revoke_started.wait(timeout=5)
            try:
                with pytest.raises(FutureTimeoutError):
                    revoke_future.result(timeout=0.2)
            finally:
                release_publish.set()
            bundle_id = publish_future.result(timeout=5)
            revoke_future.result(timeout=5)

        with database.session() as verify_session:
            bundle = verify_session.get(MarketDataBundle, bundle_id)
            snapshot = verify_session.get(MarketDataSnapshot, snapshot_id)
            assert bundle is not None and bundle.status == "invalidated"
            assert snapshot is not None and snapshot.revoked_at is not None
            published_revoked_count = verify_session.scalar(
                select(func.count(MarketDataBundleItem.id))
                .join(
                    MarketDataBundle,
                    MarketDataBundle.id == MarketDataBundleItem.bundle_id,
                )
                .join(
                    MarketDataSnapshot,
                    MarketDataSnapshot.id == MarketDataBundleItem.snapshot_id,
                )
                .where(
                    MarketDataBundle.status == "published",
                    MarketDataSnapshot.revoked_at.is_not(None),
                )
            )
            assert published_revoked_count == 0
    finally:
        release_publish.set()
        database.close()


def test_missing_blocks_while_conflict_is_audit_only_and_revocation_invalidates_bundle(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    first = ingestion.ingest(make_snapshot_input("0_basic"))
    publisher = BundlePublisher(repository)
    with pytest.raises(IncompleteBundleError) as missing:
        publisher.publish(
            symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW
        )
    assert "1_financials" in missing.value.missing_dimensions

    for dimension in DIMENSION_IDS[1:]:
        ingestion.ingest(make_snapshot_input(dimension))
    conflict = repository.add_conflict(
        MarketDataConflict(
            symbol="600519.SH",
            market="CN_EQUITY",
            dimension="0_basic",
            as_of_date=AS_OF,
            cutoff_at=cutoff_at_for_date(AS_OF, "Asia/Shanghai"),
            snapshot_id=first.id,
            field_path="price",
            candidate_values_json=[1688, 1699],
            candidate_evidence_json=[],
        )
    )
    conflicted_coverage = SnapshotResolver(repository).coverage(
        "600519.SH", "CN_EQUITY", AS_OF, now=NOW
    )
    conflicted_basic = conflicted_coverage.dimensions[0]
    assert conflicted_basic.eligible is True
    assert conflicted_basic.audit_eligible is False
    assert conflicted_basic.conflict is True
    assert conflicted_coverage.report_ready is True

    repository.resolve_conflict(
        conflict.id,
        resolution={"selected": 1688},
        resolved_by="tester",
        resolved_at=NOW,
    )
    bundle = publisher.publish(
        symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW
    )
    repository.revoke_snapshot(
        first.id, reason="fixture correction", revoked_by="tester", revoked_at=NOW
    )
    assert bundle.status == "invalidated"
    assert bundle.invalidation_reason and first.id in bundle.invalidation_reason
    with pytest.raises(BundleIntegrityError, match="invalidated|revoked"):
        BundleMaterializer(repository).materialize(bundle.id)


def test_native_bundle_publish_does_not_apply_legacy_normalized_shape_rules(
    session: Session,
) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    for dimension in DIMENSION_IDS[1:]:
        ingestion.ingest(make_snapshot_input(dimension))
    payload = make_snapshot_payload("0_basic")
    payload["price"] = True
    content_hash = snapshot_content_hash(
        symbol="600519.SH",
        market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai",
        dimension="0_basic",
        contract_version=registry.contract_version,
        as_of_date=AS_OF,
        status=SnapshotStatus.AVAILABLE,
        evidence_grade=EvidenceGrade.A,
        payload=payload,
        effective_at=PUBLISHED,
        published_at=PUBLISHED,
        source_version="direct-fixture-v1",
        source_priority=10,
        query_manifest={},
        field_sources={"$": "direct fixture"},
        series_hashes=[],
    )
    snapshot = repository.add_snapshot(
        MarketDataSnapshot(
            symbol="600519.SH",
            market="CN_EQUITY",
            exchange_timezone="Asia/Shanghai",
            dimension="0_basic",
            contract_version=registry.contract_version,
            as_of_date=AS_OF,
            status=SnapshotStatus.AVAILABLE.value,
            evidence_grade=EvidenceGrade.A.value,
            payload_json=payload,
            effective_at=PUBLISHED,
            published_at=PUBLISHED,
            observed_at=OBSERVED,
            ingested_at=NOW,
            source_version="direct-fixture-v1",
            source_priority=10,
            origin="provider",
            query_manifest_json={},
            validation_json={
                "passed": True,
                "final_status": SnapshotStatus.AVAILABLE.value,
                "contract_version": registry.contract_version,
                "contract_dimension": "0_basic",
            },
            field_sources_json={"$": "direct fixture"},
            content_hash=content_hash,
        )
    )
    proof = repository.add_evidence(
        MarketDataEvidence(
            evidence_key="direct-invalid-basic-proof",
            provider="direct-fixture",
            source_url="https://example.test/direct-invalid-basic",
            source_kind="structured",
            content_hash="d" * 64,
            published_at=PUBLISHED,
            observed_at=OBSERVED,
            grade=EvidenceGrade.A.value,
            immutable_proof=True,
        )
    )
    repository.add_snapshot_evidence(snapshot_id=snapshot.id, evidence_id=proof.id)

    publisher = BundlePublisher(repository)
    coverage = publisher.resolver.coverage(
        "600519.SH", "CN_EQUITY", AS_OF, now=NOW
    )
    basic = coverage.dimensions[0]
    assert basic.snapshot_id == snapshot.id
    assert basic.eligible is True
    # The authoritative native raw price remains 100.0. An unrelated
    # normalized-envelope type must not revive the retired ingestion contract.
    assert basic.audit_eligible is True
    assert basic.audit_reason is None
    bundle = publisher.publish(
        symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW
    )
    assert bundle.status == "published"


def test_materializer_uses_uzi_native_payload_when_extended_shape_is_invalid(
    session: Session,
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH", market="CN_EQUITY", as_of_date=AS_OF, now=NOW
    )
    items = repository.list_bundle_items(bundle.id)
    basic_item = items[0]
    basic = repository.require_snapshot(basic_item.snapshot_id)
    bad_payload = dict(basic.payload_json)
    bad_payload["price"] = True
    bad_hash = snapshot_content_hash(
        symbol=basic.symbol,
        market=basic.market,
        exchange_timezone=basic.exchange_timezone,
        dimension=basic.dimension,
        contract_version=basic.contract_version,
        as_of_date=basic.as_of_date,
        status=basic.status,
        evidence_grade=basic.evidence_grade,
        payload=bad_payload,
        effective_at=as_aware_utc(basic.effective_at),
        published_at=as_aware_utc(basic.published_at),
        source_version=basic.source_version,
        source_priority=basic.source_priority,
        query_manifest=dict(basic.query_manifest_json),
        field_sources=dict(basic.field_sources_json),
        series_hashes=[],
    )
    session.execute(
        update(MarketDataSnapshot)
        .where(MarketDataSnapshot.id == basic.id)
        .values(payload_json=bad_payload, content_hash=bad_hash)
        .execution_options(synchronize_session=False)
    )
    session.execute(
        update(MarketDataBundleItem)
        .where(MarketDataBundleItem.id == basic_item.id)
        .values(snapshot_content_hash=bad_hash)
        .execution_options(synchronize_session=False)
    )
    manifest_rows = [
        {
            "dimension": item.dimension,
            "ordinal": item.ordinal,
            "snapshot_id": item.snapshot_id,
            "content_hash": bad_hash
            if item.id == basic_item.id
            else item.snapshot_content_hash,
            "status": item.snapshot_status,
            "evidence_grade": item.evidence_grade,
        }
        for item in items
    ]
    new_manifest_hash = bundle_manifest_hash(
        symbol=bundle.symbol,
        market=bundle.market,
        as_of_date=bundle.as_of_date,
        cutoff_at=as_aware_utc(bundle.cutoff_at),
        contract_version=bundle.contract_version,
        items=manifest_rows,
    )
    session.execute(
        update(MarketDataBundle)
        .where(MarketDataBundle.id == bundle.id)
        .values(manifest_hash=new_manifest_hash)
        .execution_options(synchronize_session=False)
    )
    session.flush()
    session.expire_all()

    materialized = BundleMaterializer(repository).materialize(bundle.id)
    basic_row = next(
        row for row in materialized.snapshots if row["dimension_id"] == "0_basic"
    )
    assert basic_row["facts"]["price"] == 100.0


def test_series_points_are_content_addressed_and_reused(session: Session) -> None:
    repository = MarketDataRepository(session)
    ingestion = SnapshotIngestionService(repository)
    point = SeriesPointInput(
        series_key="unadjusted_ohlcv",
        point_at=datetime(2026, 8, 19, 7, tzinfo=timezone.utc),
        effective_at=datetime(2026, 8, 19, 7, tzinfo=timezone.utc),
        published_at=datetime(2026, 8, 19, 8, tzinfo=timezone.utc),
        observed_at=OBSERVED,
        value={"open": 1, "high": 2, "low": 1, "close": 2, "volume": 100},
        source_version="fixture-v1",
    )
    first = ingestion.ingest(make_snapshot_input("2_kline", series_points=[point]))
    second = ingestion.ingest(make_snapshot_input("2_kline", series_points=[point]))
    assert second.id == first.id
    assert len(repository.list_snapshot_series_points(first.id)) == 1


def test_bundle_core_fields_cannot_be_mutated_after_publication(
    session: Session,
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        published_by="tester",
        now=NOW,
    )
    bundle.manifest_hash = "0" * 64
    with pytest.raises(ValueError, match="immutable"):
        session.flush()


def test_report_manifest_and_items_are_append_only_except_explicit_invalidation(
    session: Session,
) -> None:
    manifest = ReportDataManifest(
        tenant_id="tenant",
        user_id="user",
        report_kind="single_stock",
        status="frozen",
        contract_version=registry.contract_version,
        evaluation_at=NOW,
        as_of_date=AS_OF,
        workflow_pins_json={"workflow_commit": "abc"},
        input_context_json={"research_profile": "lite"},
        manifest_hash="a" * 64,
        frozen_by="tester",
        frozen_at=NOW,
    )
    session.add(manifest)
    session.flush()
    item = ReportDataManifestItem(
        manifest_id=manifest.id,
        ordinal=0,
        symbol="600519.SH",
        market="CN_EQUITY",
        bundle_id="fixture-bundle",
        bundle_manifest_hash="b" * 64,
        context_json={},
    )
    session.add(item)
    session.commit()
    manifest_id = manifest.id
    item_id = item.id

    manifest = session.get(ReportDataManifest, manifest_id)
    assert manifest is not None
    manifest.manifest_hash = "c" * 64
    with pytest.raises(ValueError, match="report-data manifest is immutable"):
        session.flush()
    session.rollback()

    item = session.get(ReportDataManifestItem, item_id)
    assert item is not None
    session.delete(item)
    with pytest.raises(ValueError, match="append-only"):
        session.flush()
    session.rollback()

    manifest = session.get(ReportDataManifest, manifest_id)
    assert manifest is not None
    manifest.status = "invalidated"
    manifest.invalidated_at = NOW + timedelta(minutes=1)
    manifest.invalidation_reason = "upstream Bundle revoked"
    session.commit()

    manifest = session.get(ReportDataManifest, manifest_id)
    assert manifest is not None
    manifest.invalidation_reason = "silently rewritten"
    with pytest.raises(ValueError, match="only change during invalidation"):
        session.flush()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("symbol", "000858.SZ", "another symbol"),
        ("market", "HK_EQUITY", "another market"),
        ("as_of_date", AS_OF - timedelta(days=1), "another as-of date"),
        ("exchange_timezone", "UTC", "another exchange timezone"),
    ],
)
def test_materializer_rejects_snapshot_outside_bundle_pit_scope(
    session: Session, field: str, value, message: str
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        published_by="tester",
        now=NOW,
    )
    basic_id = repository.list_bundle_items(bundle.id)[0].snapshot_id
    session.execute(
        update(MarketDataSnapshot)
        .where(MarketDataSnapshot.id == basic_id)
        .values({field: value})
        .execution_options(synchronize_session=False)
    )
    session.flush()
    session.expire_all()

    with pytest.raises(BundleIntegrityError, match=message):
        BundleMaterializer(repository).materialize(bundle.id)


def test_materializer_recomputes_snapshot_hash_and_detects_database_tampering(
    session: Session,
) -> None:
    repository, _ = ingest_complete_set(session)
    bundle = BundlePublisher(repository).publish(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=AS_OF,
        published_by="tester",
        now=NOW,
    )
    basic_id = repository.list_bundle_items(bundle.id)[0].snapshot_id
    session.execute(
        update(MarketDataSnapshot)
        .where(MarketDataSnapshot.id == basic_id)
        .values(payload_json={"tampered": True})
    )
    session.flush()
    with pytest.raises(BundleIntegrityError, match="payload hash"):
        BundleMaterializer(repository).materialize(bundle.id)
