from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_system.api.paper_trading_service import PaperTradingError, PaperTradingService
from research_system.strategies.contracts import BacktestMode, GovernanceState, StrategyDocumentV1
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import (
    BacktestRun,
    DailyReportNode,
    DailyReportSet,
    StrategyVerification,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.paper_execution import StrategyPaperExecutionService
from research_system.strategies.service import OwnerScope, StrategyService


class _FundMarketData:
    def __init__(self) -> None:
        self.etf_price = 1.00
        self.otc_nav = 2.00
        self.otc_pct = 1.5
        self.stock_price = 10.0

    def infer_asset_type(self, symbol: str, asset_type: str | None = None) -> str:
        if asset_type:
            return asset_type
        code = symbol.split(".")[0].strip()
        if code.startswith(("50", "51", "52", "56", "58", "15", "16")):
            return "exchange_fund"
        if code == "020464":
            return "otc_fund"
        return "stock"

    def get_quote(self, symbol: str, *, refresh: bool = False) -> dict:
        atype = self.infer_asset_type(symbol)
        price = self.otc_nav if atype == "otc_fund" else (self.etf_price if atype == "exchange_fund" else self.stock_price)
        return {
            "symbol": symbol,
            "name": "半导体联接A" if atype == "otc_fund" else ("半导体ETF" if atype == "exchange_fund" else "测试股票"),
            "asset_type": atype,
            "latest_price": price,
            "unit_nav": price,
            "pct_change": self.otc_pct if atype == "otc_fund" else 2.0,
            "as_of": "2026-07-17",
            "source": {"provider_id": "test_provider"},
        }

    def get_live_quote(self, symbol: str, *, refresh: bool = True, asset_type: str | None = None) -> dict:
        atype = asset_type or self.infer_asset_type(symbol)
        price = self.otc_nav if atype == "otc_fund" else (self.etf_price if atype == "exchange_fund" else self.stock_price)
        return {
            "symbol": symbol,
            "name": "半导体联接A" if atype == "otc_fund" else ("半导体ETF" if atype == "exchange_fund" else "测试股票"),
            "asset_type": atype,
            "latest_price": price,
            "unit_nav": price,
            "bid_price_1": price,
            "ask_price_1": price,
            "pct_change": self.otc_pct if atype == "otc_fund" else 2.0,
            "as_of": "2026-07-17",
            "source": {"provider_id": "test_live_provider"},
        }

    def get_realtime_quote(self, symbol: str, *, asset_type: str | None = None, refresh: bool = True) -> dict:
        return self.get_live_quote(symbol, refresh=refresh, asset_type=asset_type)


class PaperTradingFundsAndPnlTests(unittest.TestCase):
    def test_exchange_etf_has_zero_stamp_duty_and_transfer_fee(self) -> None:
        with TemporaryDirectory() as tmp:
            market = _FundMarketData()
            service = PaperTradingService(
                database_path=Path(tmp) / "paper.sqlite3",
                market_data=market,
                clock=lambda: datetime(2026, 7, 17, 2, 0, tzinfo=UTC),
            )
            buy_order = service.place_order(
                tenant_id="t",
                user_id="u",
                symbol="512480.SH",
                side="buy",
                quantity=10000,
                client_order_id="etf-buy-1",
            )
            self.assertEqual(buy_order["asset_type"], "exchange_fund")
            self.assertEqual(buy_order["fees"]["stamp_duty"], 0.0)
            self.assertEqual(buy_order["fees"]["transfer_fee"], 0.0)
            self.assertGreater(buy_order["fees"]["commission"], 0.0)

            market.etf_price = 1.15
            portfolio = service.get_portfolio(tenant_id="t", user_id="u", refresh_quotes=True)
            self.assertEqual(len(portfolio["positions"]), 1)
            pos = portfolio["positions"][0]
            self.assertEqual(pos["asset_type"], "exchange_fund")
            self.assertGreater(pos["unrealized_pnl"], 1000.0)
            self.assertGreater(portfolio["summary"]["total_pnl"], 1000.0)
            self.assertEqual(len(portfolio["equity_curve"]), 1)

    def test_otc_fund_subscribe_confirm_valuation_redeem_and_cancel_after_hours(self) -> None:
        with TemporaryDirectory() as tmp:
            market = _FundMarketData()
            # 19:00 CST (11:00 UTC): outside continuous auction hours, OTC orders still work!
            service = PaperTradingService(
                database_path=Path(tmp) / "paper.sqlite3",
                market_data=market,
                clock=lambda: datetime(2026, 7, 15, 11, 0, tzinfo=UTC),
            )
            sub_cancel = service.place_order(
                tenant_id="t",
                user_id="u",
                symbol="020464",
                side="buy",
                amount=5000.0,
                client_order_id="otc-cancel",
            )
            self.assertEqual(sub_cancel["status"], "pending_nav")
            cancelled = service.cancel_order(tenant_id="t", user_id="u", order_id=sub_cancel["order_id"])
            self.assertEqual(cancelled["status"], "cancelled")

            sub = service.place_order(
                tenant_id="t",
                user_id="u",
                symbol="020464",
                side="buy",
                amount=10000.0,
                client_order_id="otc-sub-1",
            )
            self.assertEqual(sub["asset_type"], "otc_fund")
            self.assertEqual(sub["status"], "pending_nav")
            self.assertEqual(sub["confirm_date"], "2026-07-17")  # 15:00+ Wed -> Thu T -> Fri T+1

            # Settle via match_open_orders with force_confirm_otc=True even outside market hours!
            settled = service.match_open_orders(tenant_id="t", user_id="u", refresh=True, force_confirm_otc=True)
            self.assertEqual(settled["otc_settled_count"], 1)
            self.assertEqual(settled["matched"][0]["status"], "filled")
            confirmed_shares = settled["matched"][0]["shares"]
            self.assertAlmostEqual(confirmed_shares, (10000.0 - 15.0) / 2.0, places=4)

            # Price rises to 2.20 -> real-time unrealized P&L updates!
            market.otc_nav = 2.20
            portfolio = service.get_portfolio(tenant_id="t", user_id="u", refresh_quotes=True)
            pos = portfolio["positions"][0]
            self.assertEqual(pos["asset_type"], "otc_fund")
            self.assertAlmostEqual(pos["shares"], confirmed_shares, places=4)
            self.assertGreater(pos["unrealized_pnl"], 950.0)
            self.assertGreater(pos["day_pnl"], 0.0)

            # Redeem all shares
            redeem = service.place_order(
                tenant_id="t",
                user_id="u",
                symbol="020464",
                side="sell",
                shares=confirmed_shares,
                client_order_id="otc-redeem-1",
            )
            self.assertEqual(redeem["status"], "pending_nav")
            settled_r = service.settle_pending_otc_orders(tenant_id="t", user_id="u", refresh=True, force_confirm=True)
            self.assertEqual(settled_r["settled_count"], 1)
            self.assertGreater(settled_r["settled"][0]["realized_pnl"], 900.0)

            final_p = service.get_portfolio(tenant_id="t", user_id="u", refresh_quotes=True)
            self.assertEqual(final_p["positions"], [])
            self.assertGreater(final_p["summary"]["realized_pnl"], 900.0)

    def test_strategy_paper_execution_supports_fund_only_etf_and_otc(self) -> None:
        with TemporaryDirectory() as tmp:
            db = StrategyDatabase("sqlite:///:memory:")
            strategies = StrategyService(db, workspace_root=Path(tmp), auto_bootstrap=True)
            owner = OwnerScope("tenant-f", "user-f", "actor-f")
            doc = StrategyDocumentV1().model_dump(mode="json")
            created = strategies.create_strategy(owner, name="基金净值策略", document=doc)
            ver = strategies.publish(owner, created["id"])

            market = _FundMarketData()
            paper = PaperTradingService(
                database_path=Path(tmp) / "paper.sqlite3",
                market_data=market,
                enforce_market_hours=False,
            )
            execution = StrategyPaperExecutionService(db, paper_trading=paper)

            for code, is_etf in (("512480", True), ("020464", False)):
                assignment = strategies.create_assignment(
                    owner,
                    strategy_id=created["id"],
                    fund_code=code,
                    fund_name="测试ETF" if is_etf else "测试联接A",
                    mode=BacktestMode.FUND_ONLY,
                )
                with db.session() as session:
                    report = DailyReportSet(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        assignment_id=assignment["id"],
                        fund_code=code,
                        fund_name="测试基金",
                        as_of_date=date(2026, 8, 3),
                        effective_date=date(2026, 8, 4),
                        pin_set_hash="a" * 64,
                        revision=1,
                        status="final",
                        max_top_n=10,
                        count_coverage=1.0,
                        weight_coverage=1.0,
                        coverage=1.0,
                        source_hash=f"{code}" + "b" * 58,
                        source_run_id="run-1",
                        source_artifact_id="art-1",
                        data_gaps_json=[],
                        finalized_at=datetime.now(UTC),
                    )
                    session.add(report)
                    session.flush()
                    session.add(
                        DailyReportNode(
                            tenant_id=owner.tenant_id,
                            user_id=owner.user_id,
                            report_set_id=report.id,
                            node_type="fund_report",
                            subject_code=code,
                            canonical_key=f"fund:{code}:2026-08-03",
                            status="completed",
                            confidence=0.95,
                            data_gaps_json=[],
                            source_json={"fund_type": "ETF" if is_etf else "ETF联接"},
                        )
                    )
                    signal = TradeSignal(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        kind="fund",
                        subject_code=code,
                        strategy_version_id=ver["id"],
                        assignment_id=assignment["id"],
                        as_of_date=date(2026, 8, 3),
                        revision=1,
                        state="ALLOW_BUY",
                        score_lower_bound=82.0,
                        score_upper_bound=85.0,
                        confidence=0.92,
                        coverage=1.0,
                        reasons_json=["score_ok"],
                        source_report_set_id=report.id,
                        effective_from=date(2026, 8, 4),
                        expires_after=date(2026, 8, 7),
                        content_hash=f"{code}" + "c" * 58,
                    )
                    session.add(signal)
                    bt = BacktestRun(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        strategy_id=created["id"],
                        strategy_version_id=ver["id"],
                        strategy_content_hash=ver["content_hash"],
                        fund_code=code,
                        mode=BacktestMode.FUND_ONLY.value,
                        start_date=date(2026, 8, 1),
                        end_date=date(2026, 8, 4),
                        initial_cash=1_000_000.0,
                        benchmark_json={},
                        request_json={},
                        input_snapshot_hash=f"{code}" + "d" * 58,
                        engine_version="v1",
                        status="completed",
                    )
                    session.add(bt)
                    session.flush()
                    verify = StrategyVerification(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        strategy_version_id=ver["id"],
                        backtest_run_id=bt.id,
                        status=GovernanceState.VERIFIED.value,
                        checks_json={},
                        thresholds_json={},
                        machine_passed=True,
                        confirmed_at=datetime.now(UTC),
                    )
                    session.add(verify)
                    session.flush()
                    signal_id = signal.id
                with db.session() as session:
                    vrow = session.get(StrategyVersion, ver["id"])
                    vrow.governance_state = GovernanceState.VERIFIED.value
                binding = strategies.promote(
                    owner,
                    strategy_id=created["id"],
                    version_id=ver["id"],
                    account_id="paper-default",
                    fund_code=code,
                    mode=BacktestMode.FUND_ONLY,
                )
                order = execution.submit(
                    owner,
                    binding_id=binding["binding_id"],
                    signal_id=signal_id,
                    side="buy",
                    quantity=1000 if is_etf else 5000,
                    technical_reason="ma5_cross_above_ma20",
                    client_order_id=f"strat-{code}",
                    trading_date=date(2026, 8, 4),
                )
                expected_status = "filled" if is_etf else "pending_nav"
                self.assertEqual(order["paper_order"]["status"], expected_status)
                self.assertEqual(order["paper_order"]["asset_type"], "exchange_fund" if is_etf else "otc_fund")
            strategies.close()


if __name__ == "__main__":
    unittest.main()
