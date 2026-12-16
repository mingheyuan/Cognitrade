"""API service lifetime checks with injected factories and no background workers."""

from importlib import import_module
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from research_system.api.app import create_app
from research_system.api.config import ApiConfig
from research_system.api.dependencies import ApiRuntimeState


class Service:
    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events

    def start(self) -> None:
        self.events.append("start." + self.name)

    def close(self) -> None:
        self.events.append("close." + self.name)


def make_application(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    with_database: bool,
    fail_backtest: bool,
) -> FastAPI:
    module = import_module("research_system.api.app")
    scheduler = SimpleNamespace(
        start=lambda: events.append("scheduler.start"),
        stop=lambda: events.append("scheduler.stop"),
    )
    monkeypatch.setattr(
        module, "MemoryExpirationScheduler", Mock(return_value=scheduler)
    )
    monkeypatch.setattr(module, "ensure_workspace_layout", Mock())
    monkeypatch.setattr(
        module, "configure_telemetry", lambda: events.append("telemetry.start")
    )
    monkeypatch.setattr(
        module, "shutdown_telemetry", lambda: events.append("telemetry.stop")
    )
    settings = Mock(memory_expiration_interval_seconds=60)
    strategy = SimpleNamespace(
        database=object() if with_database else None,
        close=lambda: events.append("close.strategies"),
    )

    def backtesting(settings: object, database: object, finance: object) -> Service:
        if fail_backtest:
            raise ValueError("backtest startup")
        return Service("backtesting", events)

    return create_app(
        settings=settings,
        api_config=ApiConfig(api_token="offline"),
        agent_os_factory=Mock(return_value=SimpleNamespace(memory=object())),
        run_service_factory=lambda _: Service("runs", events),
        fund_holding_report_factory=lambda *args: Service("holdings", events),
        chat_service_factory=lambda _: object(),
        event_source_factory=lambda *args: object(),
        finance_market_data_factory=lambda _: object(),
        market_data_center_factory=lambda *args: Service("market", events),
        paper_trading_factory=lambda *args: object(),
        strategy_service_factory=lambda _: strategy,
        signal_engine_factory=lambda _: object(),
        report_orchestration_factory=lambda *args: Service("reports", events),
        strategy_backtesting_factory=backtesting,
        strategy_verification_factory=lambda _: object(),
        strategy_paper_execution_factory=lambda *args: object(),
    )


def test_repeated_lifespans_build_independent_services_and_close_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    app = make_application(monkeypatch, events, with_database=True, fail_backtest=False)
    with TestClient(app):
        first = app.state.api_runtime
    assert app.state.api_runtime is None
    with TestClient(app):
        second = cast(ApiRuntimeState, app.state.api_runtime)
        assert second.market_data_center is not first.market_data_center
        assert second.mutation_lock is not first.mutation_lock
    assert app.state.api_runtime is None
    assert (
        events
        == [
            "telemetry.start",
            "scheduler.start",
            "start.market",
            "scheduler.stop",
            "close.market",
            "close.backtesting",
            "close.reports",
            "close.holdings",
            "close.runs",
            "close.strategies",
            "telemetry.stop",
        ]
        * 2
    )


def test_failure_during_startup_closes_only_constructed_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    app = make_application(monkeypatch, events, with_database=True, fail_backtest=True)
    with pytest.raises(ValueError, match="backtest startup"), TestClient(app):
        pytest.fail("startup must propagate the factory error")
    assert app.state.api_runtime is None
    assert events == [
        "telemetry.start",
        "scheduler.start",
        "start.market",
        "scheduler.stop",
        "close.market",
        "close.holdings",
        "close.runs",
        "close.strategies",
        "telemetry.stop",
    ]


def test_database_free_runtime_skips_all_database_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    app = make_application(monkeypatch, events, with_database=False, fail_backtest=True)
    with TestClient(app):
        runtime = app.state.api_runtime
        assert runtime.market_data_center is None
        assert runtime.strategy_backtesting is None
        assert runtime.report_orchestration is None
        assert runtime.api_idempotency is None
    assert events == [
        "telemetry.start",
        "scheduler.start",
        "scheduler.stop",
        "close.holdings",
        "close.runs",
        "close.strategies",
        "telemetry.stop",
    ]
