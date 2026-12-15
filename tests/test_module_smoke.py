"""Run the offline public interfaces with pytest tests/test_module_smoke.py -k <module>."""

from domain_packs.finance_ashare.subagents.uzi_qualitative_deep_dive import (
    compact_frozen_reader_hints,
    fixed_report_inputs,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.api.routes.market_data_center import CollectionJobRequest
from research_system.common.symbols import parse_security_symbol
from research_system.contracts import BasicSnapshot
from research_system.contracts.collection_jobs import CollectionJobRequest as StoredJob
from research_system.contracts.execution_plan import ExecutionPlan
from research_system.market_data import MarketDataCollectionJob, get_dimension_contract
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.runtime.providers.frozen_documents import FrozenDocuments
from research_system.strategies.backtesting.report_condition_ledger import (
    Signal,
    allocate_cash,
)
from research_system.strategies.database import StrategyDatabase


def test_common_and_adapters_route_a_hong_kong_symbol() -> None:
    symbol = parse_security_symbol("hk700")
    route = MarketRouter().classify(symbol=symbol)
    assert route.normalized_symbol == "00700.HK"
    assert route.exchange == "hkex"


def test_api_and_contracts_preserve_the_public_job_across_storage() -> None:
    job = CollectionJobRequest.model_validate(
        {
            "symbols": [" 600519.sh ", "600519.SH"],
            "dimensions": ["0_basic"],
            "start_date": "2026-11-10",
            "end_date": "2026-11-11",
        }
    )
    assert job.symbols == ["600519.SH"]
    assert job.include_research_archive is None
    database = StrategyDatabase("sqlite://")
    database.create_schema()
    coordinator = MarketDataCollectionCoordinator(database)
    try:
        created = coordinator.create_job(
            tenant_id="smoke",
            user_id="reader",
            actor_id="reader",
            symbols=job.symbols,
            start_date=job.start_date,
            end_date=job.end_date,
            dimensions=job.dimensions,
            include_research_archive=job.include_research_archive,
            mode=job.mode,
            max_concurrency=job.max_concurrency,
            publish_when_complete=job.publish_when_complete,
            submit=False,
        )
        with database.session() as session:
            row = session.get(MarketDataCollectionJob, created["id"])
            assert row is not None
            stored = row.request_json
            assert stored["schema_version"] == "1"
            public = StoredJob.from_db(stored).public_payload()
            assert "schema_version" not in public
            assert public["symbols"] == ["600519.SH"]
            assert (
                StoredJob.from_db(
                    StoredJob.model_validate(public).to_db()
                ).public_payload()
                == public
            )
            restored = {
                k: v
                for k, v in public.items()
                if k in CollectionJobRequest.model_fields
            }
            assert CollectionJobRequest.model_validate(restored) == job
    finally:
        coordinator.close()
        database.close()


def test_market_data_and_domain_pack_share_the_selected_inputs() -> None:
    payload = {"raw": {"code": "600519", "price": "12.30"}}
    view = get_dimension_contract("0_basic").read(payload)
    assert isinstance(view, BasicSnapshot)
    assert view.price == "12.30"
    rows: list[dict[str, object]] = [
        {"symbol": view.code, "snapshot_type": "market", "facts": payload},
        {"symbol": "000001", "snapshot_type": "market"},
    ]
    selected, context, _ = fixed_report_inputs(rows, {"symbol": "600519.SH"})
    assert selected == rows[:1]
    assert context["snapshots"][0]["facts"] == payload


def test_runtime_and_domain_pack_share_one_frozen_body() -> None:
    corpus = FrozenDocuments(
        [("company_context", "同一正文"), ("evidence.macro", "同一正文")],
        input_hash="fixture",
    )
    assert corpus.identity["documents"] == 1
    hints = compact_frozen_reader_hints(corpus, {"macro": {"allowed_urls": []}})
    assert hints.count("同一正文") == 1
    assert "company_context" in hints


def test_strategies_consume_verified_plan_terms() -> None:
    plan = ExecutionPlan.from_db(
        {
            "schema_version": "1",
            "executable": True,
            "price_basis_verified": True,
            "prices": {"entry": 12, "stop": 10, "target": 16},
            "original_disclosed_weight_pct": 10,
            "max_single_stock_pct": 8,
            "entry_fraction": 0.5,
        }
    )
    terms = Signal({"id": "signal"}, plan).executable()
    assert terms is not None
    assert terms.allows_trigger(12)
    assert not terms.allows_trigger(10)
    assert allocate_cash(terms, 1000) == 40
