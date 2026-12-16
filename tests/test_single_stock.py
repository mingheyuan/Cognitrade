from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import (
    DIMENSION_IDS,
    BundlePublisher,
    MarketDataRepository,
    SnapshotIngestionService,
)
from research_system.market_data.models import ReportDataManifest
from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    ReportInputError,
    ReportInputService,
)
from research_system.schemas import RequestEnvelope
from research_system.strategies.backtesting.instruments import (
    InstrumentResolver,
    TradableInstrument,
)
from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.contracts import (
    BacktestMode,
    StrategyDocumentV1,
    StrategyDocumentV2,
    factor_conditions_template_document,
    report_conditions_template_document,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.models import CanonicalUziAnalysis
from research_system.strategies.orchestration import ReportOrchestrationService
from research_system.strategies.paper_execution import StrategyPaperExecutionService
from research_system.strategies.service import OwnerScope, StrategyService
from research_system.strategies.signals import SignalEngineService
from research_system.strategies.verification import StrategyVerificationService
from tests.market_data.pit_fixtures import AS_OF, NOW, make_snapshot_input
from tests.test_fund_holding_reports import FakeAgentOS, FakeRunService
from tests.test_strategy_paper_execution import PaperTrading

OWNER = OwnerScope("tenant", "user", "actor")
SCOPE = {"tenant_id": OWNER.tenant_id, "user_id": OWNER.user_id}
SYMBOL = "688256.SH"
MODE = BacktestMode.SINGLE_STOCK


StockTemplate = Callable[[], StrategyDocumentV1 | StrategyDocumentV2]
ReportServices = tuple[ReportOrchestrationService, FundHoldingReportService, "StockAgent"]
Record = dict[str, Any]


def test_v2_stock_modes_are_opt_in() -> None:
    for template in (report_conditions_template_document, factor_conditions_template_document):
        doc = template().model_dump(mode="json")
        assert doc["report_inputs"]["enabled_backtest_modes"] == ["holdings_portfolio"]
        for modes in (["single_stock"], ["single_stock", "holdings_portfolio"]):
            doc["report_inputs"]["enabled_backtest_modes"] = modes
            assert StrategyDocumentV2.model_validate(doc).report_inputs.enabled_backtest_modes == modes
        for modes in ([], ["fund_only"], ["single_stock", "fund_only"]):
            doc["report_inputs"]["enabled_backtest_modes"] = modes
            with pytest.raises(ValueError):
                StrategyDocumentV2.model_validate(doc)


@pytest.fixture
def strategies(tmp_path: Path) -> Iterator[StrategyService]:
    service = StrategyService(StrategyDatabase(f"sqlite:///{tmp_path / 'db.sqlite'}"), workspace_root=tmp_path)
    yield service
    service.close()


def publish(service: StrategyService, template: StockTemplate) -> Record:
    document = template().model_dump(mode="json")
    document["report_inputs"]["enabled_backtest_modes"] = ["single_stock"]
    document["report_inputs"]["independent_holding_signals_enabled"] = False
    document["execution"]["max_single_stock_pct"] = 100.0
    strategy = service.create_strategy(OWNER, name=template.__name__, document=document)
    return service.publish(OWNER, strategy["id"])


def test_assignment_uses_exchange_qualified_code(strategies: StrategyService) -> None:
    version = publish(strategies, report_conditions_template_document)

    def assign(symbol: str) -> Record:
        return strategies.create_assignment(
            OWNER, strategy_id=version["strategy_id"], fund_code=symbol, fund_name=None, mode=MODE,
        )

    for code, exchange in (("688256", "SH"), ("000001", "SZ"), ("920001", "BJ")):
        assert assign(code)["fund_code"] == f"{code}.{exchange}"
        assert InstrumentResolver.resolve_stock(code).exchange == exchange
    with pytest.raises(StrategyConflict, match="已存在"):
        assign(" 688256.sh ")
    for invalid in ("688256.SZ", "00700.HK", "AAPL"):
        with pytest.raises(StrategyDomainError):
            assign(invalid)


def publish_equity(database: StrategyDatabase) -> None:
    with database.session() as session:
        repository = MarketDataRepository(session)
        ingestion = SnapshotIngestionService(repository)
        for dimension in DIMENSION_IDS:
            item = make_snapshot_input(dimension)
            if dimension == "0_basic":
                item.payload["symbol"] = SYMBOL
                item.payload["raw"].update(
                    code=SYMBOL, market_hist={"adjust": "", "latest_bar": {"date": AS_OF.isoformat(), "close": 100}},
                )
                item.query_manifest.update(provider=item.evidence[0].provider, pit_safe=True)
            ingestion.ingest(item.model_copy(update={"symbol": SYMBOL}))
        BundlePublisher(repository).publish(
            symbol=SYMBOL, market="CN_EQUITY", as_of_date=AS_OF, cutoff_at=NOW, now=NOW, published_by="test",
        )


class StockAgent(FakeAgentOS):
    def handle_request(self, request: RequestEnvelope, *, run_id: str) -> None:
        assert request.constraints["data_source_mode"] == "bundle_only"
        assert request.slots["market_data_bundle"]["symbol"] == SYMBOL
        super().handle_request(request, run_id=run_id)
        native = self.details[run_id]["artifacts"][0]
        native["confidence"] = 1.0
        native["content"]["results"][0].update(
            symbol="688256",
            raw={"dimensions": {"0_basic": {"data": {"price": 100.0, "code": SYMBOL}}}},
            synthesis={
                "ticker": SYMBOL, "overall_score": 85, "verdict_label": "可以蹲一蹲",
                "dashboard": {"battle_plan": {"entry": "¥92.00", "stop": "¥85.00", "target": "¥125.00"}},
            },
            panel={"signal_distribution": {"bullish": 35, "neutral": 10, "bearish": 5, "skip": 1}},
        )


@pytest.fixture
def reports(strategies: StrategyService, tmp_path: Path) -> Iterator[ReportServices]:
    db = strategies.database
    publish_equity(db)
    settings = SimpleNamespace(runs_root=tmp_path / "runs")
    agent = StockAgent(settings.runs_root)
    runs = FakeRunService([], agent)
    runs.report_input_service = ReportInputService(DatabaseReportInputGateway(db))
    batches = FundHoldingReportService(settings=settings, agent_os=agent, run_service=runs)
    jobs = ReportOrchestrationService(
        db, run_service=runs, holding_report_service=batches, workspace_root=tmp_path,
        signal_engine=SignalEngineService(db), start_scheduler=False,
    )
    yield jobs, batches, agent
    jobs.close()
    batches.close()


def completed(get: Callable[[OwnerScope, str], Record], row: Record) -> Record:
    deadline = monotonic() + 10
    while row["status"] in {"queued", "running"} and monotonic() < deadline:
        sleep(0.02)
        row = get(OWNER, row["id"])
    assert row["status"] == "completed", (row["error_summary"], row.get("progress"))
    return row


def test_single_stock_freezes_only_target_equity(reports: ReportServices) -> None:
    _, batches, _ = reports
    args = dict(single_stock=True, top_n=1, as_of_date=AS_OF, profile="medium", **SCOPE)
    batch = batches.create_batch(fund_code="688256", stock_name="测试股", **args)
    assert batch["single_stock"] and batch["fund_bundle_id"] is None
    assert batch["fund_code"] == SYMBOL and batch["holding_source"] == "single_stock_equity_bundle"
    holding, = batch["holdings"]
    assert (holding["symbol"], holding["canonical_symbol"], holding["name"]) == ("688256", SYMBOL, "测试股")
    manifest = batches.frozen_report_manifest(batch["batch_id"], **SCOPE)
    assert manifest["report_kind"] == "single_stock"
    assert not manifest.get("dependencies")
    item, = manifest["items"]
    assert (item["symbol"], item["market"], item["weight"]) == (SYMBOL, "CN_EQUITY", 100.0)
    assert batch["equity_bundle_id"] == item["bundle_id"]
    with pytest.raises(ReportInputError, match="标的不一致"):
        batches.create_batch(fund_code="000001", report_manifest=manifest, **args)
    with pytest.raises(ReportInputError, match="没有已发布"):
        batches.create_batch(fund_code="000001", **args)
    deadline = monotonic() + 5
    while batch["status"] == "running" and monotonic() < deadline:
        sleep(0.02)
        batch = batches.detail(batch["batch_id"], **SCOPE)
    assert batch["status"] == "completed"


def run_daily(strategies: StrategyService, reports: ReportServices, version: Record) -> tuple[Record, Record]:
    jobs, _, _ = reports
    assignment = strategies.create_assignment(
        OWNER, strategy_id=version["strategy_id"], fund_code="688256", fund_name="测试股", mode=MODE,
    )
    args = {"assignment_id": assignment["id"], "start_date": AS_OF, "end_date": AS_OF}
    assert jobs.estimate(OWNER, **args)["unique_stock_analysis_upper_bound"] == 1
    job = completed(jobs.get_job, jobs.create_job(OWNER, **args, effective_date_policy="backfill_next_trading_day"))
    report = jobs.get_report_set(OWNER, job["progress"]["report_set_ids"][0])
    assert job["request"]["top_n"] == report["max_top_n"] == 1
    assert report["fund_code"] == SYMBOL and report["status"] == "final"
    assert report["coverage"] == report["count_coverage"] == report["weight_coverage"] == 1.0
    node, = [row for row in report["nodes"] if row["node_type"] == "holding_uzi"]
    assert node["subject_code"] == "688256" and node["subject_name"] == "测试股"
    assert node["disclosed_weight_pct"] == node["effective_weight_pct"] == 100.0
    return job, report


def test_single_stock_reuses_canonical_analysis(strategies: StrategyService, reports: ReportServices) -> None:
    jobs, batches, agent = reports
    job, report = run_daily(strategies, reports, publish(strategies, report_conditions_template_document))
    retry = completed(jobs.get_job, jobs.retry(OWNER, job["id"], full_rerun=True, confirmed=True))
    batch = batches.detail(retry["progress"]["batches"][AS_OF.isoformat()], **SCOPE)
    assert batch["holdings"][0]["canonical_reused"]
    assert len(agent.details) == 1
    with strategies.database.session() as session:
        analysis = session.scalars(select(CanonicalUziAnalysis)).one()
        assert analysis.symbol == "688256" and analysis.status == "completed"
        assert analysis.run_id == batch["holdings"][0]["child_run_id"]
        assert analysis.as_of_date == report["as_of_date"]
        manifest = session.get(ReportDataManifest, batch["report_manifest_id"])
        assert "fund_code" not in manifest.input_context_json
        MarketDataRepository(session).invalidate_bundle(batch["equity_bundle_id"], reason="test revocation")
    revoked = batches.detail(batch["batch_id"], **SCOPE)
    assert revoked["report_manifest_status"] == "invalidated"
    assert not revoked["holdings"][0]["report_available"]


def prices(instrument: TradableInstrument, *_: object) -> list[Record]:
    assert instrument.instrument_id == "SH:688256"
    return [
        {"date": f"2026-08-{day}", "open": price, "close": price, "high": price, "low": price}
        for day, price in [(20, 100), (21, 90), (24, 91), (25, 105)]
    ]


@pytest.mark.parametrize(("template", "reason"), [
    (report_conditions_template_document, "native_positive_verdict"),
    (factor_conditions_template_document, "factor_entry_rules_met"),
])
def test_single_stock_v2_signal_and_backtest(
    strategies: StrategyService, reports: ReportServices, tmp_path: Path, template: StockTemplate, reason: str,
) -> None:
    version = publish(strategies, template)
    _, report = run_daily(strategies, reports, version)
    result = SignalEngineService(strategies.database).recompute(
        OWNER, assignment_id=report["assignment_id"], report_set_id=report["id"],
    )
    assert result["fund_signal"] is None
    signal, = result["holding_signals"]
    assert (signal["kind"], signal["subject_code"]) == ("holding_stock", "688256")
    assert signal["reasons"] == [reason]
    plan = signal["execution_plan"]
    assert plan["original_disclosed_weight_pct"] == plan["max_single_stock_pct"] == 100.0
    assert plan["price_basis_verified"] and plan["entry_permitted"]
    backtests = StrategyBacktestService(
        strategies.database, market_data_gateway=MarketDataGateway(series_loader=prices),
        object_store_root=tmp_path / "objects", recover=False,
    )
    args = {
        "strategy_version_id": version["id"], "fund_code": "688256", "mode": MODE,
        "start_date": AS_OF, "end_date": date(2026, 8, 25),
    }
    try:
        preflight = backtests.preflight(OWNER, **args)
        assert preflight["fund_code"] == SYMBOL and preflight["available_report_count"] == 1
        assert preflight["can_run"] and preflight["ready"]
        run = completed(backtests.get, backtests.create(OWNER, **args, initial_cash=1_000_000))
        assert run["fund_code"] == SYMBOL and run["mode"] == "single_stock"
        history = backtests.list(OWNER, fund_code="688256", mode=MODE)
        assert [row["id"] for row in history["backtests"]] == [run["id"]]
        outcome = run["result"]
        buy = outcome["trades"][0]
        assert buy["side"] == "buy" and buy["signal_id"] == signal["id"]
        assert outcome["benchmarks"]["initial_disclosed_weights_static"] == {
            "status": "available", "invested_weight": 1.0, "cash_weight": 0.0, "return_pct": 5.0,
        }
    finally:
        backtests.close()


def test_v1_single_stock_backtest_and_paper_order(
    strategies: StrategyService, reports: ReportServices, tmp_path: Path,
) -> None:
    version = publish(strategies, StrategyDocumentV1)
    _, report = run_daily(strategies, reports, version)
    db = strategies.database
    signal, = SignalEngineService(db).list_signals(OWNER, assignment_id=report["assignment_id"])["signals"]
    assert (signal["subject_code"], signal["kind"], signal["state"]) == ("688256", "holding_stock", "ALLOW_BUY")

    class TechnicalEntry:
        engine_version = "test-entry"

        def events(self, **kwargs: object) -> list[Record]:
            return [{"date": "2026-08-21", "side": "buy", "signal_id": signal["id"],
                     "technical_reason": "ma5_cross_above_ma20"}]

    backtests = StrategyBacktestService(
        db, market_data_gateway=MarketDataGateway(series_loader=prices), signal_core=TechnicalEntry(),
        object_store_root=tmp_path / "objects", recover=False,
    )
    try:
        run = completed(backtests.get, backtests.create(
            OWNER, strategy_version_id=version["id"], fund_code=SYMBOL, mode=MODE,
            start_date=AS_OF, end_date=date(2026, 8, 25), initial_cash=1_000_000,
        ))
        assert run["result"]["trades"][0]["signal_ids"] == [signal["id"]]
        completed(backtests.get, backtests.retry(OWNER, run["id"]))
    finally:
        backtests.close()
    verification = StrategyVerificationService(db)
    check = verification.create(
        OWNER, strategy_version_id=version["id"], backtest_run_id=run["id"], thresholds={"minimum_sample_days": 4},
    )
    assert check["machine_passed"], check["checks"]
    verification.confirm(OWNER, check["id"])
    binding = strategies.promote(
        OWNER, strategy_id=version["strategy_id"], version_id=version["id"],
        account_id="paper-default", fund_code="688256", mode=MODE,
    )
    assert binding["fund_code"] == SYMBOL
    paper = PaperTrading()
    StrategyPaperExecutionService(db, paper_trading=paper).submit(
        OWNER, binding_id=binding["binding_id"], signal_id=signal["id"], side="buy", quantity=100,
        technical_reason="ma5_cross_above_ma20", client_order_id="stock-order", trading_date=date(2026, 8, 24),
    )
    assert paper.calls[0]["symbol"] == "688256" and paper.calls[0]["asset_type"] == "stock"
