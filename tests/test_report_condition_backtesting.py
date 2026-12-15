from __future__ import annotations

import time
from copy import deepcopy
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.market_data_gateway import MarketSeries
from research_system.strategies.backtesting.report_condition_ledger import (
    run_report_conditions,
    select_signal,
)
from research_system.strategies.backtesting.result_store import json_content_hash
from research_system.strategies.backtesting.service import (
    StrategyBacktestService,
    native_plan_readiness,
)
from research_system.strategies.contracts import (
    BacktestMode,
    StrategyDocumentV1,
    StrategyDocumentV2,
    parse_strategy_document,
    report_conditions_template_document,
    strategy_content_hash,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import DailyReportNode, DailyReportSet
from research_system.strategies.report_conditions import report_condition_calculation
from research_system.strategies.service import OwnerScope, StrategyService
from research_system.strategies.signals import SignalEngineService

SYMBOL = "688012.SH"


def make_report_node(verdict="可以蹲（偏弱）", **changes):
    values = {
        "id": "node",
        "subject_code": SYMBOL,
        "status": "completed",
        "confidence": 0.1,
        "disclosed_weight_pct": 10.0,
        "data_gaps_json": [],
        "artifact_id": "artifact",
        "content_hash": "a" * 64,
        "source_json": {
            "report_allowed": True,
            "critical_count": 0,
            "reference_price_evidence": {
                "status": "verified",
                "subject_code": SYMBOL,
                "price": 10.0,
                "trade_date": "2026-08-03",
                "as_of_date": "2026-08-03",
                "provider": "offline_fixture",
                "snapshot_id": "basic-snapshot",
                "snapshot_content_hash": "b" * 64,
                "bundle_id": "stock-bundle",
                "bundle_manifest_hash": "c" * 64,
                "basis": "raw_unadjusted",
                "currency": "CNY",
                "price_unit": "per_share",
                "source_field": "0_basic.data.price",
            },
            "synthesis": {
                "ticker": SYMBOL,
                "verdict_label": verdict,
                "overall_score": 65.0,
                "dashboard": {
                    "battle_plan": {
                        "entry": "¥9.20",
                        "stop": "¥8.50",
                        "target": "¥12.50",
                        "position": "分批建仓 · 勿满仓",
                    }
                },
            },
        },
    }
    values.update(changes)
    return SimpleNamespace(**values)


def make_condition_report():
    return SimpleNamespace(
        id="report", revision=1, as_of_date=date(2026, 8, 3), data_gaps_json=[]
    )


def _signal(verdict="可以蹲（偏弱）"):
    calculation = report_condition_calculation(
        make_report_node(verdict), make_condition_report(), StrategyDocumentV2()
    )
    return {
        **calculation,
        "id": "signal",
        "kind": "holding_stock",
        "source_report_set_id": "report",
        "as_of_date": "2026-08-03",
        "effective_from": "2026-08-04",
        "expires_after": "2026-08-06",
        "revision": 1,
    }


def _bars():
    return [
        {
            "date": day,
            "open": opening,
            "close": closing,
            "high": max(opening or closing, closing),
            "low": min(opening or closing, closing),
        }
        for day, opening, closing in [
            ("2026-08-03", 9.0, 9.0),
            ("2026-08-04", 9.0, 9.0),
            ("2026-08-05", 9.1, 9.0),
            ("2026-08-06", 9.1, 9.0),
            ("2026-08-07", 10.0, 12.6),
            ("2026-08-10", 12.7, 12.6),
        ]
    ]


def _run(signals=None, bars=None):
    document = StrategyDocumentV2()
    return run_report_conditions(
        instruments={SYMBOL: InstrumentResolver.resolve_stock("688012")},
        bars_by_symbol={SYMBOL: bars or _bars()},
        stock_signals={SYMBOL: [_signal()] if signals is None else signals},
        adapter=ExchangeExecutionAdapter.stock(document),
        initial_cash=1_000_000,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 10),
    )


def test_v1_canonical_hash_unchanged_and_v2_explicit():
    # Captured from the V1 contract before report-condition support.
    assert (
        strategy_content_hash(StrategyDocumentV1())
        == "56fb84360afbc86c5fc05046f833aa4812a8b00acc2f821bff2d95f51b19e731"
    )
    payload = report_conditions_template_document().model_dump(mode="json")
    assert isinstance(parse_strategy_document(payload), StrategyDocumentV2)
    assert "technical_rule" not in payload["execution"]
    assert "signal_thresholds" not in payload
    assert "fund_composite" not in payload
    with pytest.raises(ValueError):
        StrategyDocumentV1.model_validate(payload)


def test_verdict_and_native_values_frozen_without_rounding_reclassification():
    negative = report_condition_calculation(
        make_report_node("观望偏多"), make_condition_report(), StrategyDocumentV2()
    )
    assert not negative["execution_plan"][
        "entry_permitted"
    ]  # displayed score rounds to 65.0
    for verdict in ("值得重仓", "可以蹲一蹲", "可以蹲（偏弱） · 2 派看多 / 3 派看空"):
        node = make_report_node(verdict)
        result = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())
        assert result["execution_plan"][
            "entry_permitted"
        ]  # confidence 0.1 is not another gate
        node.source_json["synthesis"]["dashboard"]["battle_plan"]["stop"] = "¥1"
        assert result["execution_plan"]["native_battle_plan"]["stop"] == "¥8.50"


def test_unknown_range_or_missing_lineage_is_not_an_executable_plan():
    node = make_report_node(content_hash=None)
    node.source_json["synthesis"]["dashboard"]["battle_plan"]["entry"] = (
        "¥9.00-9.20 分批"
    )
    result = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())
    assert not result["execution_plan"]["entry_permitted"]
    assert "battle_plan_prices_not_executable" in result["reasons"]
    assert "report_artifact_lineage_missing" in result["reasons"]


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"status": "unavailable"}, "report_reference_price_unverified"),
        ({"basis": "qfq"}, "report_reference_price_basis_unverified"),
        ({"currency": "HKD"}, "report_reference_price_basis_unverified"),
        ({"subject_code": "600519.SH"}, "report_reference_price_symbol_mismatch"),
        ({"trade_date": "2026-08-04"}, "report_reference_price_date_mismatch"),
        ({"as_of_date": "2026-08-02"}, "report_reference_price_date_mismatch"),
        ({"trade_date": ""}, "report_reference_price_date_unverified"),
        ({"snapshot_content_hash": ""}, "report_reference_price_lineage_missing"),
        ({"price": 11.0}, "battle_plan_reference_price_mismatch"),
    ],
)
def test_price_basis_requires_the_fixed_raw_basic_anchor(changes, expected):
    node = make_report_node()
    node.source_json["reference_price_evidence"].update(changes)
    plan = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
        "execution_plan"
    ]
    assert not plan["entry_permitted"]
    assert plan["adjustment"] is None
    assert expected in plan["errors"]
    assert plan["suggested_collection"] == {
        "symbols": [SYMBOL],
        "market": "CN_EQUITY",
        "dimensions": ["0_basic"],
        "start_date": "2026-08-03",
        "end_date": "2026-08-03",
        "mode": "force_all",
    }


def test_missing_price_proof_is_not_defaulted_raw_and_qfq_technical_data_is_not_the_anchor():
    node = make_report_node()
    node.source_json.pop("reference_price_evidence")
    plan = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
        "execution_plan"
    ]
    assert not plan["executable"]
    assert not plan["price_basis_verified"]
    node = make_report_node()
    node.source_json["technical"] = {"adjustment": "qfq", "close": 7.0}
    plan = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
        "execution_plan"
    ]
    assert plan["entry_permitted"]
    assert plan["prices"] == {"entry": 9.2, "stop": 8.5, "target": 12.5}


def test_stored_pre_proof_v2_plan_cannot_trade_by_claiming_raw():
    signal = _signal()
    signal["execution_plan"].pop("price_basis_verified")
    result = _run([signal])
    assert not result["trades"]
    assert any(
        row["reason"] == "report_plan_not_executable"
        and row["errors"] == ["report_reference_price_unverified"]
        for row in result["execution_decisions"]
    )


def test_missing_native_report_stays_blocked_without_inventing_price_collection():
    node = make_report_node(status="failed", artifact_id=None, content_hash=None)
    node.source_json.pop("synthesis")
    node.source_json.update(
        report_allowed=False,
        reference_price_evidence={
            "status": "not_evaluated",
            "reason": "missing_native_report",
        },
    )
    plan = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
        "execution_plan"
    ]
    assert not plan["executable"] and not plan["entry_permitted"]
    assert "holding_report_unavailable" in plan["errors"]
    assert plan["suggested_collection"] is None


def test_real_native_results_and_context_link_use_canonical_artifact_lineage():
    node = make_report_node(artifact_id="holding-context-link")
    synthesis = node.source_json.pop("synthesis")
    node.source_json.update(
        results=[{"symbol": SYMBOL, "synthesis": synthesis, "report_allowed": True}],
        canonical_artifact_id="native-analysis-artifact",
        canonical_content_hash=node.content_hash,
        context_link_artifact_id=node.artifact_id,
    )
    plan = report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
        "execution_plan"
    ]
    assert plan["entry_permitted"]
    assert plan["source_field"] == "results[0].synthesis.dashboard.battle_plan"
    assert plan["source_artifact_id"] == "native-analysis-artifact"
    assert plan["source_content_hash"] == node.content_hash
    assert plan["context_link_artifact_id"] == "holding-context-link"
    node.source_json["canonical_content_hash"] = "b" * 64
    assert (
        "report_artifact_lineage_mismatch"
        in report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
            "reasons"
        ]
    )
    node.source_json.pop("canonical_artifact_id")
    assert (
        "report_artifact_lineage_missing"
        in report_condition_calculation(node, make_condition_report(), StrategyDocumentV2())[
            "reasons"
        ]
    )


def test_first_half_budget_once_and_locked_exit_after_expiration_and_new_negative_report():
    replacement = deepcopy(_signal("回避"))
    replacement.update(
        id="new-negative", as_of_date="2026-08-05", effective_from="2026-08-06", expires_after="2026-08-10"
    )
    replacement["execution_plan"]["prices"] = {
        "entry": 14.0,
        "stop": 12.0,
        "target": 20.0,
    }
    result = _run([_signal(), replacement])
    assert [(row["date"], row["side"]) for row in result["trades"]] == [
        ("2026-08-05", "buy"),
        ("2026-08-10", "sell"),
    ]
    buy, sell = result["trades"]
    assert (
        buy["gross_value"] < 50_000
    )  # 10% original fund weight × 50%; no renormalization
    assert buy["quantity"] == 5400
    assert buy["price"] == 9.1  # next real opening, not entry threshold 9.2
    assert sell["locked_plan_signal_id"] == "signal"
    assert sell["condition"] == "target"
    assert not result["ending_positions"]


def test_opening_gap_cancels_entry_and_missing_open_does_not_fill_at_close():
    bars = _bars()
    bars[2]["open"] = 8.4
    result = _run(bars=bars)
    # A cancelled instruction is not a consumed first tranche: the same
    # still-valid plan can trigger at the next close and fill the next open.
    assert [(row["date"], row["side"]) for row in result["trades"]] == [
        ("2026-08-06", "buy"),
        ("2026-08-10", "sell"),
    ]
    assert result["trades"][0]["order_date"] == "2026-08-05"
    assert result["consumed_plan_ids"] == ["signal"]
    assert any(
        row["reason"] == "opening_gap_outside_stop_target"
        for row in result["execution_decisions"]
    )
    bars = _bars()
    bars[2]["open"] = None
    result = _run(bars=bars)
    assert result["trades"][0]["date"] == "2026-08-06"
    assert any(
        row["reason"] == "real_open_unavailable"
        for row in result["execution_decisions"]
    )


def test_nonpositive_new_report_cancels_unfilled_entry_and_never_uses_ma():
    replacement = deepcopy(_signal("谨慎"))
    replacement.update(
        id="new", as_of_date="2026-08-04", effective_from="2026-08-05", expires_after="2026-08-07"
    )
    result = _run([_signal(), replacement])
    assert not result["trades"]
    assert any(
        row["reason"] == "entry_plan_expired_or_replaced"
        for row in result["execution_decisions"]
    )


def test_expiry_includes_three_sessions_and_prevents_fourth_session_fill():
    bars = _bars()
    bars[1]["close"] = 10.0  # no entry on first valid day
    bars[2]["close"] = 10.0
    result = _run(bars=bars)
    assert not result[
        "trades"
    ]  # day-three close queues, day-four opening has no permission
    cancellations = [
        row
        for row in result["execution_decisions"]
        if row["reason"] == "entry_plan_expired_or_replaced"
    ]
    assert cancellations[0]["date"] == "2026-08-07"
    assert not result["consumed_plan_ids"]


def test_insufficient_budget_does_not_consume_plan_before_later_affordable_open():
    signal = _signal()
    # Raw weight × 50% leaves 1,000 CNY; 10.1 cannot buy a board lot plus fees.
    signal["execution_plan"]["original_disclosed_weight_pct"] = 0.2
    bars = _bars()
    bars[2]["open"] = 10.1
    result = _run([signal], bars)
    buy = result["trades"][0]
    assert (buy["date"], buy["side"], buy["quantity"]) == ("2026-08-06", "buy", 100)
    assert result["consumed_plan_ids"] == ["signal"]
    assert any(
        row["reason"] == "insufficient_first_tranche_budget"
        for row in result["execution_decisions"]
    )


def test_consumed_plan_cannot_reenter_even_if_its_permission_has_not_expired():
    signal = _signal()
    # Longer validity isolates the consumption guard from the independent
    # three-session contract, covered by the expiry test above.
    signal["expires_after"] = "2026-08-10"
    bars = _bars()
    bars[2]["close"] = 8.0
    bars[3].update(open=8.1, close=9.0)
    bars[4].update(open=9.0, close=9.0)
    bars[5].update(open=9.0, close=9.0)
    result = _run([signal], bars)
    assert [row["side"] for row in result["trades"]] == ["buy", "sell"]
    assert any(
        row["reason"] == "plan_first_tranche_consumed"
        for row in result["execution_decisions"]
    )


@pytest.mark.parametrize(
    "change, reason",
    [
        ("no_report", "no_effective_report_plan"),
        ("negative", "native_verdict_no_new_entry"),
        ("invalid", "report_plan_not_executable"),
        ("missing_close", "close_unavailable_condition_not_evaluated"),
        ("above_entry", "entry_price_not_reached"),
        ("below_stop", "close_at_or_below_stop"),
    ],
)
def test_every_unfilled_close_has_a_condition_reason(change, reason):
    bars = _bars()
    signal = _signal("谨慎" if change == "negative" else "可以蹲（偏弱）")
    if change == "invalid":
        signal["execution_plan"].update(
            executable=False,
            entry_permitted=False,
            errors=["battle_plan_prices_not_executable"],
        )
    if change in {"missing_close", "above_entry", "below_stop"}:
        bars[1]["close"] = {
            "missing_close": None,
            "above_entry": 10.0,
            "below_stop": 8.5,
        }[change]
    result = _run([] if change == "no_report" else [signal], bars)
    rows = [
        row
        for row in result["execution_decisions"]
        if row.get("phase") == "close" and row["date"] == "2026-08-04"
    ]
    assert len(rows) == 1
    assert rows[0]["reason"] == reason
    if change != "no_report":
        assert (
            rows[0]["source_content_hash"]
            == signal["execution_plan"]["source_content_hash"]
        )
    if change == "invalid":
        assert rows[0]["errors"] == ["battle_plan_prices_not_executable"]


def test_condition_audit_includes_queued_filled_waiting_and_held_nontrigger():
    bars = _bars()
    bars[2]["open"] = None
    result = _run(bars=bars)
    decisions = result["execution_decisions"]
    assert {row["reason"] for row in decisions} >= {
        "entry_condition_met",
        "real_open_unavailable",
        "order_already_pending",
        "next_real_open_fill",
        "exit_conditions_not_met",
        "target_condition_met",
    }
    assert len([row for row in decisions if row.get("phase") == "close"]) == 6
    assert (
        sum(
            row["status"] == "queued" and row["condition"] == "entry"
            for row in decisions
        )
        == 1
    )


def test_stop_stays_active_after_expiry_and_does_not_reenter_same_consumed_plan():
    bars = _bars()
    bars[3]["close"] = 8.0
    bars[4].update(open=8.1, close=9.0)
    result = _run(bars=bars)
    assert [
        (row["date"], row["side"], row["condition"]) for row in result["trades"]
    ] == [
        ("2026-08-05", "buy", "entry"),
        ("2026-08-07", "sell", "stop"),
    ]


def test_missing_daily_close_carries_valuation_and_never_synthesizes_exit():
    bars = _bars()
    bars = [row for row in bars if row["date"] != "2026-08-06"]
    result = _run(bars=bars)
    by_day = {row["date"]: row for row in result["equity_curve"]}
    assert by_day["2026-08-06"]["equity"] == by_day["2026-08-05"]["equity"]
    assert any(
        row["status"] == "valuation_carried" for row in result["execution_decisions"]
    )


class FrozenGateway:
    def __init__(self):
        self.symbols = []

    def get_series(self, *args, **kwargs):
        raise AssertionError("V2 cannot use the live/network-enabled gateway")

    def get_frozen_series(self, instrument, **kwargs):
        self.symbols.append(instrument.code)
        bars = _bars()
        return MarketSeries(
            instrument,
            tuple(bars),
            json_content_hash(bars),
            {
                "provider": "offline_test_snapshot",
                "evidence_mode": "fixture",
                "adjustment": "raw",
                "currency": "CNY",
                "price_unit": "per_share",
            },
        )


class NoTechnicalSignals:
    engine_version = "must_not_execute"

    def events(self, **kwargs):
        raise AssertionError("V2 cannot run MA or any technical signal core")


@pytest.mark.parametrize("scenario", ["blocked", "unverified_price", "watch"])
def test_preflight_distinguishes_ten_blocked_plans_from_legal_watch_cash_replay(
    tmp_path, scenario
):
    database = StrategyDatabase("sqlite:///:memory:")
    strategies = StrategyService(database, workspace_root=tmp_path)
    owner = OwnerScope("tenant", "user", "actor")
    strategy = strategies.create_strategy(owner, name="input readiness")
    version = strategies.publish(owner, strategy["id"])
    assignment = strategies.create_assignment(
        owner,
        strategy_id=strategy["id"],
        fund_code="020464",
        fund_name="fixture",
        mode=BacktestMode.HOLDINGS_PORTFOLIO,
    )
    symbols = [f"6000{index:02}.SH" for index in range(10)]
    with database.session() as session:
        report = DailyReportSet(
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            assignment_id=assignment["id"],
            fund_code="020464",
            as_of_date=date(2026, 8, 3),
            effective_date=date(2026, 8, 4),
            pin_set_hash="b" * 64,
            revision=1,
            status="final_partial",
            max_top_n=10,
            count_coverage=1.0,
            coverage=1.0,
            source_hash="c" * 64,
            finalized_at=datetime.now(UTC),
        )
        session.add(report)
        session.flush()
        report_id = report.id
        for rank, symbol in enumerate(symbols, 1):
            source = make_report_node(
                "观望偏多" if scenario == "watch" else "可以蹲一蹲"
            ).source_json
            source["synthesis"]["ticker"] = symbol
            source["reference_price_evidence"]["subject_code"] = symbol
            if scenario == "blocked":
                source.update(report_allowed=False, critical_count=1)
            elif scenario == "unverified_price":
                source.pop("reference_price_evidence")
            session.add(
                DailyReportNode(
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    report_set_id=report.id,
                    node_type="holding_uzi",
                    subject_code=symbol,
                    status="completed",
                    rank=rank,
                    confidence=0.8,
                    disclosed_weight_pct=5.0,
                    effective_weight_pct=5.0,
                    canonical_key=f"readiness:{symbol}",
                    artifact_id=f"artifact:{symbol}",
                    content_hash="a" * 64,
                    source_json=source,
                    data_gaps_json=[],
                )
            )
    result = SignalEngineService(database).recompute(
        owner,
        assignment_id=assignment["id"],
        report_set_id=report_id,
    )
    assert len(result["holding_signals"]) == 10
    assert all(row["expires_after"] is not None for row in result["holding_signals"])
    gateway = FrozenGateway()
    backtests = StrategyBacktestService(
        database,
        market_data_gateway=gateway,
        object_store_root=tmp_path / "objects",
        signal_core=NoTechnicalSignals(),
        recover=False,
    )
    request = {
        "strategy_version_id": version["id"],
        "fund_code": "020464",
        "mode": BacktestMode.HOLDINGS_PORTFOLIO,
        "start_date": date(2026, 8, 3),
        "end_date": date(2026, 8, 6),
    }
    try:
        preflight = backtests.preflight(owner, **request)
        assert preflight["signal_count"] == 10
        assert preflight["signal_coverage"] == 0.75
        assert preflight["market_data_symbol_count"] == 10
        assert not preflight["market_data_missing"]
        assert set(gateway.symbols) == {symbol.split(".")[0] for symbol in symbols}
        run_request = {
            **request,
            "mode": request["mode"].value,
            "start_date": "2026-08-03",
            "end_date": "2026-08-06",
            "initial_cash": 1_000_000,
            "benchmark": {"hs300": False},
        }
        if scenario != "watch":
            assert not preflight["can_run"] and not preflight["ready"]
            assert preflight["executable_plan_count"] == 0
            assert preflight["executable_plan_coverage"] == 0
            assert preflight["blocked_plan_count"] == 10
            assert len(preflight["report_plan_blockers"]) == 10
            assert all(row["reasons"] for row in preflight["report_plan_blockers"])
            if scenario == "unverified_price":
                assert all(
                    row["suggested_collection"]["dimensions"] == ["0_basic"]
                    for row in preflight["report_plan_blockers"]
                )
            with pytest.raises(StrategyConflict) as blocked:
                backtests.create(owner, **request, initial_cash=1_000_000)
            assert blocked.value.code == "backtest_report_plans_blocked"
            assert len(blocked.value.details["report_plan_blockers"]) == 10
            # A job queued by an older build must not bypass the same guard.
            with pytest.raises(StrategyConflict) as queued:
                backtests._run(owner, run_request)
            assert queued.value.code == "backtest_report_plans_blocked"
        else:
            assert preflight["can_run"]
            assert preflight["executable_plan_count"] == 10
            assert preflight["executable_plan_coverage"] == 0.75
            assert not preflight["report_plan_blockers"]
            outcome, _, _ = backtests._run(owner, run_request)
            assert not outcome["trades"]
            assert outcome["report_plan_readiness"]["executable_plan_count"] == 10
            assert any(
                row["reason"] == "native_verdict_no_new_entry"
                for row in outcome["execution_decisions"]
            )
    finally:
        backtests.close()


def test_ledger_and_readiness_prefer_newer_report_over_late_revision():
    day = date(2026, 11, 30)
    newer = {
        **_signal(), "id": "friday", "as_of_date": "2026-11-27", "revision": 1,
        "effective_from": "2026-11-30", "expires_after": "2026-12-02", "state": "ALLOW_BUY",
    }
    older = {
        **newer, "id": "thursday", "as_of_date": "2026-11-26", "revision": 4, "state": "WATCH",
        "execution_plan": {**newer["execution_plan"], "executable": False},
    }
    future = {**older, "id": "monday", "as_of_date": "2026-11-30", "effective_from": "2026-12-01"}
    rows = [future, newer, older]
    assert select_signal(rows, day.isoformat()) is newer
    assert native_plan_readiness(rows, [day])["executable_plan_covered_dates"] == [day]


@pytest.mark.parametrize("invalid", [{}, {"as_of_date": ""}, {"as_of_date": None}])
def test_report_condition_selection_requires_as_of_date_once_effective(invalid):
    row = _signal()
    del row["as_of_date"]
    row.update(invalid)
    assert select_signal([row], "2026-08-03") is None
    assert not native_plan_readiness([row], [date(2026, 8, 3)])["executable_plan_covered_dates"]
    with pytest.raises(ValueError, match="missing required as_of_date"):
        select_signal([row], "2026-08-04")
    with pytest.raises(ValueError, match="missing required as_of_date"):
        native_plan_readiness([row], [date(2026, 8, 4)])


def test_executable_coverage_does_not_count_a_blocked_plan_or_superseded_permission():
    old = _signal()
    blocked = deepcopy(old)
    blocked.update(id="blocked", state="BLOCKED", revision=2)
    # Even contradictory stored executable=True flags cannot override BLOCKED.
    readiness = native_plan_readiness([old, blocked], [date(2026, 8, 4)])
    assert readiness["executable_plan_count"] == 1
    assert readiness["executable_plan_coverage"] == 0
    assert readiness["report_plan_blockers"][0]["reasons"] == ["report_signal_blocked"]


def test_service_freezes_market_manifest_and_runs_without_fund_gate_or_failed_stock_removal(
    tmp_path: Path,
):
    database = StrategyDatabase("sqlite:///:memory:")
    service = StrategyService(database, workspace_root=tmp_path)
    owner = OwnerScope("tenant", "user", "actor")
    strategy = service.create_strategy(owner, name="native replay")
    assert strategy["draft"]["document"]["metadata"]["schema_version"] == "2"
    version = service.publish(owner, strategy["id"])
    assert version["schema_version"] == "2"
    assert version["signal_model"] == "report_conditions_v1"
    assignment = service.create_assignment(
        owner,
        strategy_id=strategy["id"],
        fund_code="020464",
        fund_name="测试基金",
        mode=BacktestMode.HOLDINGS_PORTFOLIO,
    )
    with database.session() as session:
        report = DailyReportSet(
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            assignment_id=assignment["id"],
            fund_code="020464",
            as_of_date=date(2026, 8, 3),
            effective_date=date(2026, 8, 4),
            pin_set_hash="b" * 64,
            revision=1,
            status="final_partial",
            max_top_n=10,
            count_coverage=0.1,
            coverage=0.1,
            source_hash="c" * 64,
            finalized_at=datetime.now(UTC),
        )
        session.add(report)
        session.flush()
        report_id = report.id
        for symbol, state in ((SYMBOL, "completed"), ("688200.SH", "failed")):
            source = make_report_node().source_json
            source["synthesis"]["ticker"] = symbol
            session.add(
                DailyReportNode(
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    report_set_id=report_id,
                    node_type="holding_uzi",
                    subject_code=symbol,
                    status=state,
                    rank=1 if state == "completed" else 2,
                    confidence=0.1,
                    disclosed_weight_pct=10.0,
                    effective_weight_pct=99.0,
                    canonical_key=f"report:{symbol}",
                    artifact_id=f"artifact:{symbol}",
                    content_hash="a" * 64,
                    source_json=source,
                    data_gaps_json=[],
                )
            )
    signals = SignalEngineService(database).recompute(
        owner, assignment_id=assignment["id"], report_set_id=report_id
    )
    assert signals["fund_signal"] is None
    assert len(signals["holding_signals"]) == 2
    assert {row["expires_after"] for row in signals["holding_signals"]} == {
        date(2026, 8, 6)
    }
    gateway = FrozenGateway()
    backtests = StrategyBacktestService(
        database,
        market_data_gateway=gateway,
        object_store_root=tmp_path / "objects",
        signal_core=NoTechnicalSignals(),
        recover=False,
    )
    try:
        preflight = backtests.preflight(
            owner,
            strategy_version_id=version["id"],
            fund_code="020464",
            mode=BacktestMode.HOLDINGS_PORTFOLIO,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 10),
        )
        assert preflight["can_run"] and preflight["ready"]
        assert preflight["missing_report_dates"]
        with pytest.raises(StrategyConflict, match="日报不完整"):
            backtests.create(
                owner, strategy_version_id=version["id"], fund_code="020464",
                mode=BacktestMode.HOLDINGS_PORTFOLIO, start_date=date(2026, 8, 3),
                end_date=date(2026, 8, 10), initial_cash=1_000_000,
                report_policy="require_complete",
            )
        row = backtests.create(
            owner,
            strategy_version_id=version["id"],
            fund_code="020464",
            mode=BacktestMode.HOLDINGS_PORTFOLIO,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 10),
            initial_cash=1_000_000,
            benchmark={"hs300": False},
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = backtests.get(owner, row["id"])
            if result["status"] not in {"queued", "running"}:
                break
            time.sleep(0.02)
        assert result["status"] == "completed", result
        outcome = result["result"]
        assert sorted(set(gateway.symbols)) == ["688012", "688200"]
        assert outcome["metrics"]["trade_count"] == 2
        assert Path(outcome["market_data_manifest"]["uri"]).is_file()
        assert outcome["trades"][0]["source_artifact_id"] == f"artifact:{SYMBOL}"
        assert all(row["signal_lineage"] for row in outcome["trades"])
        manifest_hash = outcome["market_data_manifest"]["content_hash"]

        def missing_market(*args, **kwargs):
            raise StrategyConflict(
                "market_history_missing",
                "数据中心缺少行情，请显式补采",
                details={
                    "suggested_collection": {"symbol": SYMBOL, "dimension": "2_kline"}
                },
            )

        gateway.get_frozen_series = missing_market
        replay = backtests.create(
            owner,
            strategy_version_id=version["id"],
            fund_code="020464",
            mode=BacktestMode.HOLDINGS_PORTFOLIO,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 10),
            initial_cash=1_000_000,
            benchmark={"hs300": False},
            market_data_manifest_hash=manifest_hash,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            replay = backtests.get(owner, replay["id"])
            if replay["status"] not in {"queued", "running"}:
                break
            time.sleep(0.02)
        assert replay["status"] == "completed", replay
        assert replay["result_content_hash"] == result["result_content_hash"]
        assert replay["input_snapshot_hash"] == result["input_snapshot_hash"]
        with pytest.raises(StrategyConflict) as wrong_owner:
            backtests._read_market_manifest(
                manifest_hash,
                tenant_id="other",
                user_id=owner.user_id,
                start_date=date(2026, 8, 3),
                end_date=date(2026, 8, 10),
            )
        assert wrong_owner.value.code == "market_manifest_not_found"
        with pytest.raises(StrategyConflict) as missing:
            backtests.create(
                owner,
                strategy_version_id=version["id"],
                fund_code="020464",
                mode=BacktestMode.HOLDINGS_PORTFOLIO,
                start_date=date(2026, 8, 3),
                end_date=date(2026, 8, 10),
                initial_cash=999_999,
                benchmark={"hs300": False},
            )
        assert missing.value.code == "backtest_market_data_incomplete"
        assert (
            missing.value.details["market_data_missing"][0]["suggested_collection"][
                "dimension"
            ]
            == "2_kline"
        )
    finally:
        backtests.close()
        service.close()


@pytest.fixture
def native_backtest(tmp_path: Path):
    from datetime import timedelta

    database = StrategyDatabase("sqlite:///:memory:")
    service = StrategyService(database, workspace_root=tmp_path)
    owner = OwnerScope("tenant", "user", "actor")
    strategy = service.create_strategy(owner, name="require complete t+1")
    version = service.publish(owner, strategy["id"])
    assignment = service.create_assignment(
        owner,
        strategy_id=strategy["id"],
        fund_code="020464",
        fund_name="测试基金",
        mode=BacktestMode.HOLDINGS_PORTFOLIO,
    )

    def add_report(day, *, revision=1, delay=1, status="final"):
        with database.session() as session:
            report = DailyReportSet(
                tenant_id=owner.tenant_id,
                user_id=owner.user_id,
                assignment_id=assignment["id"],
                fund_code="020464",
                as_of_date=day,
                effective_date=day + timedelta(days=delay),
                pin_set_hash="b" * 64,
                revision=revision,
                status="final",
                max_top_n=10,
                count_coverage=1.0,
                coverage=1.0,
                source_hash="c" * 64,
                finalized_at=datetime.now(UTC),
            )
            session.add(report)
            session.flush()
            report_id = report.id
            source = make_report_node().source_json
            source["reference_price_evidence"]["as_of_date"] = day.isoformat()
            source["reference_price_evidence"]["trade_date"] = day.isoformat()
            source["synthesis"]["ticker"] = SYMBOL
            session.add(
                DailyReportNode(
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    report_set_id=report_id,
                    node_type="holding_uzi",
                    subject_code=SYMBOL,
                    status="completed",
                    rank=1,
                    confidence=0.8,
                    disclosed_weight_pct=10.0,
                    effective_weight_pct=100.0,
                    canonical_key=f"report:{SYMBOL}:{day.isoformat()}",
                    artifact_id=f"artifact:{SYMBOL}:{day.isoformat()}",
                    content_hash="a" * 64,
                    source_json=source,
                    data_gaps_json=[],
                )
            )
        SignalEngineService(database).recompute(
            owner, assignment_id=assignment["id"], report_set_id=report_id
        )
        if status != "final":
            with database.session() as session:
                session.get(DailyReportSet, report_id).status = status
        return report_id

    gateway = FrozenGateway()
    backtests = StrategyBacktestService(
        database,
        market_data_gateway=gateway,
        object_store_root=tmp_path / "objects",
        signal_core=NoTechnicalSignals(),
        recover=False,
    )
    request = {
        "strategy_version_id": version["id"], "fund_code": "020464",
        "mode": BacktestMode.HOLDINGS_PORTFOLIO, "start_date": date(2026, 8, 3),
    }
    try:
        yield owner, backtests, request, add_report
    finally:
        backtests.close()
        service.close()


def test_preflight_and_require_complete_count_end_date_report_with_next_day_signal(native_backtest):
    owner, backtests, request, add_report = native_backtest
    request["end_date"] = date(2026, 8, 4)
    first = add_report(request["start_date"])
    add_report(request["end_date"])
    preflight = backtests.preflight(owner, **request)
    assert preflight["available_report_count"] == 2
    assert preflight["missing_report_dates"] == []
    assert preflight["report_coverage"] == 1.0
    assert preflight["signal_count"] == 1
    row = backtests.create(
        owner, **request, initial_cash=1_000_000, benchmark={"hs300": False},
        report_policy="require_complete",
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        res = backtests.get(owner, row["id"])
        if res["status"] not in {"queued", "running"}:
            break
        time.sleep(0.02)
    assert res["status"] == "completed", res
    assert res["result"]["report_set_ids"] == [first]


def test_native_backtest_counts_dates_and_prunes_only_final_revisions(native_backtest):
    owner, backtests, request, add_report = native_backtest
    request["end_date"] = date(2026, 8, 7)
    monday = request["start_date"]
    first = add_report(monday)
    deferred = add_report(monday, revision=2, delay=2)
    for day, status in enumerate(("building", "failed", "blocked"), start=4):
        add_report(date(2026, 8, day), status=status)

    preflight = backtests.preflight(owner, **request)
    assert preflight["available_report_count"] == 1
    assert preflight["signal_count"] == 2
    assert preflight["missing_report_dates"] == [date(2026, 8, day) for day in range(4, 8)]
    with pytest.raises(StrategyConflict, match="日报不完整"):
        backtests.create(owner, **request, initial_cash=1_000_000, report_policy="require_complete")
    inputs = backtests._load_inputs(owner, request)
    assert [row.id for row in inputs.reports] == [first, deferred]

    add_report(monday, revision=3, delay=2)
    latest = add_report(monday, revision=4, status="final_partial")
    assert backtests.preflight(owner, **request)["signal_count"] == 1
    inputs = backtests._load_inputs(owner, request)
    assert [row.source_report_set_id for row in inputs.signals] == [latest]
    assert [row.id for row in inputs.reports] == [latest]


def test_factor_entry_policy_hash_compat_validation_and_next_open_execution():
    from research_system.strategies.contracts import (
        FactorEntryPolicy,
        FactorEntryRule,
        ReportConditionRules,
    )

    baseline = StrategyDocumentV2()
    explicit_none = StrategyDocumentV2(report_signal=ReportConditionRules(factor_entry=None))
    assert strategy_content_hash(baseline) == strategy_content_hash(explicit_none)

    with pytest.raises(ValueError, match="未知的正式 UZI 持仓因子"):
        FactorEntryRule(factor_id="unknown_factor", op=">=", threshold=50.0)
    with pytest.raises(ValueError, match="因子入场模式至少需要 1 条"):
        FactorEntryPolicy(mode="factor_all", rules=[])

    factor_doc = StrategyDocumentV2(
        report_signal=ReportConditionRules(
            factor_entry=FactorEntryPolicy(
                mode="factor_all",
                rules=[
                    FactorEntryRule(factor_id="uzi_overall_score", op=">=", threshold=60.0),
                    FactorEntryRule(factor_id="uzi_panel_net_sentiment", op=">=", threshold=50.0),
                ],
                min_active_panel_ratio=60.0,
                entry_price_mode="next_open_market",
            )
        )
    )
    node = make_report_node(verdict="观望偏多")
    node.source_json["panel"] = {
        "panel_consensus": 58.0,
        "signal_distribution": {"bullish": 20, "neutral": 20, "bearish": 5, "skip": 6},
    }
    node.source_json["synthesis"]["overall_score"] = 65.0
    report = SimpleNamespace(
        id="rep-1", revision=1, as_of_date=date(2026, 8, 3), data_gaps_json=[]
    )
    calc = report_condition_calculation(node, report, factor_doc)
    assert calc["state"] == "ALLOW_BUY"
    assert calc["reasons"] == ["factor_entry_rules_met"]
    assert calc["execution_plan"]["entry_permitted"] is True
    assert calc["execution_plan"]["entry_price_mode"] == "next_open_market"
    assert calc["execution_plan"]["factor_evaluation"]["passed"] is True

    # Low active ratio must reject entry
    low_active_doc = StrategyDocumentV2(
        report_signal=ReportConditionRules(
            factor_entry=FactorEntryPolicy(
                mode="factor_all",
                rules=[FactorEntryRule(factor_id="uzi_overall_score", op=">=", threshold=60.0)],
                min_active_panel_ratio=95.0,
                entry_price_mode="next_open_market",
            )
        )
    )
    rejected = report_condition_calculation(node, report, low_active_doc)
    assert rejected["state"] == "WATCH"
    assert rejected["reasons"] == ["factor_entry_rules_not_met"]
    assert rejected["execution_plan"]["entry_permitted"] is False

    # Confirm next_open_market triggers real buy trade in run_report_conditions even when close > battle_plan.entry (9.20)
    instrument = InstrumentResolver.resolve_stock(SYMBOL.split(".")[0], "中微公司")
    bars = {
        SYMBOL: [
            {"date": "2026-08-03", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-08-04", "open": 9.9, "high": 10.5, "low": 9.8, "close": 10.2},
            {"date": "2026-08-05", "open": 10.5, "high": 10.8, "low": 10.3, "close": 10.6},
        ]
    }
    signals = {
        SYMBOL: [
            {
                "id": "sig-factor-1",
                "as_of_date": "2026-08-03",
                "effective_from": "2026-08-04",
                "expires_after": "2026-08-06",
                "source_report_set_id": "rep-1",
                **calc,
            }
        ]
    }
    ledger = run_report_conditions(
        instruments={SYMBOL: instrument},
        bars_by_symbol=bars,
        stock_signals=signals,
        adapter=ExchangeExecutionAdapter.stock(factor_doc),
        initial_cash=1_000_000,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 5),
    )
    assert ledger["metrics"]["trade_count"] == 1
    assert ledger["trades"][0]["side"] == "buy"
    assert ledger["trades"][0]["date"] == "2026-08-04"
    assert ledger["trades"][0]["price"] == 9.9
    assert "next_open_market_assumes_report_ready_before_open_live_late_report_defers_to_next_open" in ledger["execution_limitations"]

    # Suspended / missing T+1 open defers within validity window to T+2 open
    bars_suspended = deepcopy(bars)
    bars_suspended[SYMBOL][1]["open"] = None
    ledger_deferred = run_report_conditions(
        instruments={SYMBOL: instrument},
        bars_by_symbol=bars_suspended,
        stock_signals=signals,
        adapter=ExchangeExecutionAdapter.stock(factor_doc),
        initial_cash=1_000_000,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 5),
    )
    assert ledger_deferred["metrics"]["trade_count"] == 1
    assert ledger_deferred["trades"][0]["date"] == "2026-08-05"
    assert ledger_deferred["trades"][0]["price"] == 10.5
    assert any(
        d["date"] == "2026-08-04" and d["reason"] == "real_open_unavailable"
        for d in ledger_deferred["execution_decisions"]
    )


def test_rolling_overnight_buy_condition_budget_audit_and_rejection():
    instrument = InstrumentResolver.resolve_stock(SYMBOL.split(".")[0], "中微公司")
    bars = {
        SYMBOL: [
            {"date": "2026-08-03", "open": 9.5, "high": 9.6, "low": 9.0, "close": 9.5},
            {"date": "2026-08-04", "open": 9.4, "high": 9.5, "low": 9.0, "close": 9.15},
            {"date": "2026-08-05", "open": 9.2, "high": 14.0, "low": 9.1, "close": 13.5},
            {"date": "2026-08-06", "open": 13.5, "high": 13.8, "low": 13.2, "close": 13.4},
        ]
    }
    sig_old = _signal()
    sig_old["id"] = "sig-old"
    sig_old["effective_from"] = "2026-08-04"
    sig_old["expires_after"] = "2026-08-06"
    sig_old["execution_plan"]["original_disclosed_weight_pct"] = 10.0  # budget = 50,000

    sig_new_ok = _signal()
    sig_new_ok["id"] = "sig-new-ok"
    sig_new_ok["as_of_date"] = "2026-08-04"
    sig_new_ok["effective_from"] = "2026-08-05"
    sig_new_ok["expires_after"] = "2026-08-07"
    sig_new_ok["execution_plan"]["original_disclosed_weight_pct"] = 20.0  # budget = 100,000
    sig_new_ok["execution_plan"]["prices"] = {"entry": 9.30, "stop": 8.60, "target": 13.0}

    # Case 1: trigger close (9.15) <= new entry (9.30) -> rolls cleanly with new weight & target/stop
    res_roll = run_report_conditions(
        instruments={SYMBOL: instrument},
        bars_by_symbol=bars,
        stock_signals={SYMBOL: [sig_old, sig_new_ok]},
        adapter=ExchangeExecutionAdapter.stock(StrategyDocumentV2()),
        initial_cash=1_000_000,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 6),
    )
    assert [(t["date"], t["side"]) for t in res_roll["trades"]] == [
        ("2026-08-05", "buy"),
        ("2026-08-06", "sell"),
    ]
    buy_trade, sell_trade = res_roll["trades"]
    assert buy_trade["rolled_from_signal_id"] == "sig-old"
    assert buy_trade["locked_plan_signal_id"] == "sig-new-ok"
    assert buy_trade["gross_value"] > 50_000  # recalculated from 20% new disclosed weight
    assert sell_trade["locked_plan_signal_id"] == "sig-new-ok"
    assert sell_trade["condition"] == "target"
    assert "sig-new-ok" in res_roll["consumed_plan_ids"]
    assert any(
        d.get("status") == "filled" and d.get("rolled_from_signal_id") == "sig-old"
        for d in res_roll["execution_decisions"]
    )

    # Case 2: trigger close (9.15) > new entry (9.05) -> roll rejected
    sig_new_lower = _signal()
    sig_new_lower["id"] = "sig-new-low"
    sig_new_lower["as_of_date"] = "2026-08-04"
    sig_new_lower["effective_from"] = "2026-08-05"
    sig_new_lower["expires_after"] = "2026-08-07"
    sig_new_lower["execution_plan"]["prices"] = {"entry": 9.05, "stop": 8.40, "target": 12.5}
    res_reject = run_report_conditions(
        instruments={SYMBOL: instrument},
        bars_by_symbol=bars,
        stock_signals={SYMBOL: [sig_old, sig_new_lower]},
        adapter=ExchangeExecutionAdapter.stock(StrategyDocumentV2()),
        initial_cash=1_000_000,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 6),
    )
    assert res_reject["trades"] == []
    assert any(
        d["date"] == "2026-08-05" and d["reason"] == "entry_plan_replaced_condition_not_met"
        for d in res_reject["execution_decisions"]
    )


def test_open_cash_allocation_order_sells_then_pending_buys_then_next_open_market():
    from research_system.strategies.contracts import (
        FactorEntryPolicy,
        FactorEntryRule,
        ReportConditionRules,
    )

    # Sells on 08-04 free cash first, overnight pending buy on 688041 consumes freed cash before 688012 Option-A buy
    sym_sell = "002371.SZ"
    sym_overnight = "688041.SH"
    sym_factor = "688012.SH"
    instruments = {
        s: InstrumentResolver.resolve_stock(s.split(".")[0], s)
        for s in (sym_sell, sym_overnight, sym_factor)
    }
    bars = {
        sym_sell: [
            {"date": "2026-08-03", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-08-04", "open": 10.0, "high": 10.0, "low": 8.0, "close": 8.0},
            {"date": "2026-08-05", "open": 8.2, "high": 8.5, "low": 8.0, "close": 8.4},
        ],
        sym_overnight: [
            {"date": "2026-08-03", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-08-04", "open": 10.0, "high": 10.0, "low": 9.0, "close": 9.1},
            {"date": "2026-08-05", "open": 9.1, "high": 9.5, "low": 9.0, "close": 9.4},
        ],
        sym_factor: [
            {"date": "2026-08-03", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-08-04", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-08-05", "open": 9.9, "high": 10.2, "low": 9.8, "close": 10.1},
        ],
    }
    sig_sell_buy = _signal()
    sig_sell_buy["id"] = "sig-sell"
    sig_sell_buy["as_of_date"] = "2026-07-31"
    sig_sell_buy["effective_from"] = "2026-08-03"
    sig_sell_buy["expires_after"] = "2026-08-05"
    sig_sell_buy["execution_plan"]["subject_code"] = "002371"
    sig_sell_buy["execution_plan"]["original_disclosed_weight_pct"] = 80.0
    sig_sell_buy["execution_plan"]["max_single_stock_pct"] = 80.0
    sig_sell_buy["execution_plan"]["entry_fraction"] = 1.0
    sig_sell_buy["execution_plan"]["prices"] = {"entry": 10.2, "stop": 8.5, "target": 15.0}

    sig_overnight = _signal()
    sig_overnight["id"] = "sig-ov"
    sig_overnight["effective_from"] = "2026-08-04"
    sig_overnight["expires_after"] = "2026-08-06"
    sig_overnight["execution_plan"]["subject_code"] = "688041"
    sig_overnight["execution_plan"]["original_disclosed_weight_pct"] = 80.0
    sig_overnight["execution_plan"]["max_single_stock_pct"] = 80.0
    sig_overnight["execution_plan"]["entry_fraction"] = 1.0

    factor_doc = StrategyDocumentV2(
        report_signal=ReportConditionRules(
            factor_entry=FactorEntryPolicy(
                mode="factor_all",
                rules=[FactorEntryRule(factor_id="uzi_overall_score", op=">=", threshold=60.0)],
                min_active_panel_ratio=60.0,
                entry_price_mode="next_open_market",
            )
        )
    )
    fac_node = make_report_node(verdict="观望偏多")
    fac_node.source_json["panel"] = {
        "panel_consensus": 58.0,
        "signal_distribution": {"bullish": 20, "neutral": 20, "bearish": 5, "skip": 6},
    }
    fac_node.source_json["synthesis"]["overall_score"] = 65.0
    sig_factor = {
        **report_condition_calculation(fac_node, make_condition_report(), factor_doc),
        "id": "sig-fac",
        "as_of_date": "2026-08-04",
        "effective_from": "2026-08-05",
        "expires_after": "2026-08-07",
        "source_report_set_id": "rep-2",
    }
    assert sig_factor["execution_plan"]["entry_permitted"] is True
    sig_factor["execution_plan"]["original_disclosed_weight_pct"] = 80.0
    sig_factor["execution_plan"]["max_single_stock_pct"] = 80.0
    sig_factor["execution_plan"]["entry_fraction"] = 1.0

    # On 08-05: 002371 sells freeing cash -> 688041 overnight pending buy runs -> 688012 Option-A runs last
    ledger = run_report_conditions(
        instruments=instruments,
        bars_by_symbol=bars,
        stock_signals={
            sym_sell: [sig_sell_buy],
            sym_overnight: [sig_overnight],
            sym_factor: [sig_factor],
        },
        adapter=ExchangeExecutionAdapter.stock(factor_doc),
        initial_cash=1_500,
        start_date=date(2026, 8, 3),
        end_date=date(2026, 8, 5),
    )
    # 2,000 cash -> 002371 buys 100 @ 10.0 on 08-04 (leaves ~995 cash), sells @ 8.2 on 08-05 (cash ~1813),
    # then 688041 buys 100 @ 9.1 on 08-05 (leaves ~901 cash), leaving < 990 so 688012 Option-A gets insufficient budget!
    assert [(t["date"], t["symbol"], t["side"]) for t in ledger["trades"]] == [
        ("2026-08-04", "002371", "buy"),
        ("2026-08-05", "002371", "sell"),
        ("2026-08-05", "688041", "buy"),
    ]
    assert any(
        d["date"] == "2026-08-05" and d["symbol"] == sym_factor and d["reason"] == "insufficient_first_tranche_budget"
        for d in ledger["execution_decisions"]
    )


def test_dual_site_slimming_preserves_repair_plans_on_failed_and_completed_nodes(tmp_path: Path):
    from datetime import timedelta

    from research_system.market_data.report_repairs import report_repair_plan
    from research_system.strategies.factors import extract_uzi_stock_factors
    from research_system.strategies.models import CanonicalUziAnalysis, OrchestrationJob
    from research_system.strategies.orchestration import ReportOrchestrationService
    from research_system.strategies.reports.canonical import (
        can_slim_holding_uzi_source,
        slim_holding_uzi_source,
    )

    as_of = date(2026, 8, 3)
    today = date(2026, 8, 5)
    failed_content = {
        "source_commit": "abc123",
        "profile": "medium",
        "report_allowed": False,
        "critical_count": 1,
        "results": [
            {
                "symbol": SYMBOL,
                "raw": {
                    "ticker": SYMBOL,
                    "dimensions": {
                        "0_basic": {"data": {"code": SYMBOL, "price": 10.0}},
                        "2_kline": {"_market_data_observation": {"reason_code": "native_empty_input_not_retained"}},
                    },
                },
                "qualitative_execution": {
                    "pending_evidence": [{"dimension": "15_events", "url": "https://example.com/a.pdf"}],
                    "input_gaps": ["2_kline:frozen_citations_unavailable"],
                    "errors": ["7_industry:timeout"],
                },
                "self_review": {
                    "issues": [
                        {
                            "severity": "critical",
                            "category": "data",
                            "dim": "2_kline",
                            "issue": "kline_missing",
                            "evidence": "required_but_unavailable",
                            "failure_records": [{"stage": "qualitative_deep_dive", "kind": "source_gap"}],
                        }
                    ],
                    "execution_status": {
                        "failure_records": [{"stage": "synthesis", "kind": "llm_stage_deadline"}],
                    },
                },
            }
        ],
        "recovery_history": [{"attempt": 1, "exhausted_reason": "unchanged_recovery_state_after_recompute"}],
    }

    completed_with_repairs = {
        **make_report_node().source_json,
        "source_commit": "abc123",
        "profile": "medium",
        "report_allowed": True,
        "critical_count": 0,
        "results": [
            {
                "symbol": SYMBOL,
                "report_allowed": True,
                "raw": {
                    "ticker": SYMBOL,
                    "dimensions": {
                        "0_basic": {"data": {"code": SYMBOL, "name": "中微公司", "price": 10.0, "currency": "CNY"}},
                        "2_kline": {"_market_data_observation": {"reason_code": "native_empty_input_not_retained"}, "huge_blob": "x" * 1000},
                    },
                },
                "panel": {
                    "ticker": SYMBOL,
                    "panel_consensus": 62.5,
                    "consensus_valid": True,
                    "long_active": 32,
                    "short_consensus": 40.0,
                    "extra_noise": "m" * 1000,
                },
                "synthesis": {**make_report_node().source_json["synthesis"], "huge_prose": "y" * 2000},
                "qualitative_execution": {
                    "pending_evidence": [{"dimension": "15_events", "url": "https://example.com/b.pdf"}],
                    "input_gaps": ["8_materials:frozen_citations_unavailable"],
                    "errors": ["9_futures:minor_warn"],
                    "huge_transcript": "z" * 2000,
                },
                "self_review": {
                    "issues": [
                        {
                            "severity": "warning",
                            "category": "style",
                            "dim": "15_events",
                            "issue": "minor_note",
                            "failure_records": [{"stage": "events", "kind": "agent_content_invalid"}],
                        }
                    ],
                    "execution_status": {
                        "failure_records": [{"stage": "qualitative_B", "kind": "agent_content_invalid"}],
                        "verbose_log": "w" * 2000,
                    },
                },
                "recovery_history": [{"attempt": 1, "exhausted_reason": "max_stage_retries"}],
            }
        ],
        "recovery_history": [{"attempt": 1, "exhausted_reason": "max_stage_retries"}],
    }

    def _decision_fields(plan: dict[str, Any]) -> dict[str, Any]:
        out = deepcopy(plan)
        if isinstance(out.get("recovery"), dict):
            out["recovery"].pop("input_hash", None)
        return out

    assert can_slim_holding_uzi_source("failed", failed_content) is False
    assert can_slim_holding_uzi_source("completed", {**failed_content, "report_allowed": False}) is False
    assert can_slim_holding_uzi_source("completed", {**completed_with_repairs, "critical_count": 1}) is False
    assert can_slim_holding_uzi_source("completed", completed_with_repairs) is True

    # Completed node slimming preserves all repair_plan() decisions & factors
    before_plan = report_repair_plan(completed_with_repairs, symbol=SYMBOL, as_of=as_of, today=today)
    slimmed_completed = slim_holding_uzi_source(completed_with_repairs)
    assert slimmed_completed["storage_mode"] == "slim_v1"
    after_plan = report_repair_plan(slimmed_completed, symbol=SYMBOL, as_of=as_of, today=today)
    assert _decision_fields(before_plan) == _decision_fields(after_plan)
    assert after_plan["recovery"]["kind"] != "complete"
    assert extract_uzi_stock_factors(completed_with_repairs) == extract_uzi_stock_factors(slimmed_completed)

    # End-to-end DB persistence check for BOTH DailyReportNode and CanonicalUziAnalysis
    database = StrategyDatabase(f"sqlite:///{tmp_path / 'slim_dual.db'}")
    StrategyService(database, workspace_root=tmp_path / "ws", auto_bootstrap=True).close()
    owner = OwnerScope(tenant_id="default", user_id="u1", actor_id="actor1")

    class StubRunService:
        def artifacts(self, run_id: str, **_kwargs):
            content = failed_content if run_id == "run-failed" else completed_with_repairs
            return {
                "artifacts": [
                    {
                        "artifact_type": "uzi_native_analysis",
                        "artifact_id": f"art-{run_id}",
                        "content_hash": "h" * 64,
                        "confidence": 0.8,
                        "content": content,
                        "risk_flags": [],
                    }
                ]
            }

    class DummyHoldingService:
        pass

    svc = ReportOrchestrationService(
        database,
        run_service=StubRunService(),
        holding_report_service=DummyHoldingService(),
        workspace_root=tmp_path / "ws",
        start_scheduler=False,
    )
    try:
        with database.session() as session:
            session.add(
                DailyReportSet(
                    id="rs-slim-test",
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    fund_code="020464",
                    fund_name="测试基金",
                    as_of_date=as_of,
                    effective_date=as_of + timedelta(days=1),
                    revision=1,
                    pin_set_hash="p" * 64,
                    status="building",
                    max_top_n=2,
                    count_coverage=0.0,
                    coverage=0.0,
                    source_hash="s" * 64,
                    data_gaps_json=[],
                )
            )
            session.add(
                OrchestrationJob(
                    id="job-slim",
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    job_type="single_day",
                    idempotency_key="idem-slim-test",
                    status="running",
                    request_json={},
                    progress_json={},
                )
            )
            session.flush()
            for sym, key in [(SYMBOL, "can-ok"), ("688041.SH", "can-fail")]:
                session.add(
                    CanonicalUziAnalysis(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        canonical_key=key,
                        symbol=sym,
                        as_of_date=as_of,
                        pin_set_hash="p" * 64,
                        status="reserved",
                        producer_job_id="job-slim",
                        source_json={},
                        data_gaps_json=[],
                    )
                )
        batch = {
            "holdings": [
                {"symbol": SYMBOL, "name": "中微公司", "rank": 1, "fund_weight_pct": 10.0, "supported": True, "report_available": True, "child_run_id": "run-ok", "status": "completed"},
                {"symbol": "688041.SH", "name": "海光信息", "rank": 2, "fund_weight_pct": 10.0, "supported": True, "report_available": False, "child_run_id": "run-failed", "status": "failed", "error": "failed"},
            ]
        }
        owned = {SYMBOL: "can-ok", "688041.SH": "can-fail"}
        svc._publish_canonical_results(owner, job_id="job-slim", owned=owned, batch=batch, as_of=as_of, pin_hash="p" * 64)
        svc._finalize_report_set(owner, report_set_id="rs-slim-test", batch=batch, frozen={"bundles": []}, pin_hash="p" * 64, as_of=as_of, manifest_hashes={SYMBOL: "m1", "688041.SH": "m2"})

        with database.session() as session:
            can_ok = session.query(CanonicalUziAnalysis).filter_by(canonical_key="can-ok").one()
            can_fail = session.query(CanonicalUziAnalysis).filter_by(canonical_key="can-fail").one()
            node_ok = session.query(DailyReportNode).filter_by(report_set_id="rs-slim-test", subject_code=SYMBOL).one()
            node_fail = session.query(DailyReportNode).filter_by(report_set_id="rs-slim-test", subject_code="688041.SH").one()

            assert can_ok.source_json.get("storage_mode") == "slim_v1"
            assert node_ok.source_json.get("storage_mode") == "slim_v1"
            assert can_fail.source_json.get("storage_mode") is None
            assert node_fail.source_json.get("storage_mode") is None

            assert _decision_fields(report_repair_plan(can_ok.source_json, symbol=SYMBOL, as_of=as_of, today=today)) == _decision_fields(before_plan)
            assert _decision_fields(report_repair_plan(node_ok.source_json, symbol=SYMBOL, as_of=as_of, today=today)) == _decision_fields(before_plan)
            expected_fail_plan = report_repair_plan(failed_content, symbol="688041.SH", as_of=as_of, today=today)
            assert report_repair_plan(can_fail.source_json, symbol="688041.SH", as_of=as_of, today=today) == expected_fail_plan
            assert report_repair_plan(node_fail.source_json, symbol="688041.SH", as_of=as_of, today=today) == expected_fail_plan
    finally:
        svc.close()
