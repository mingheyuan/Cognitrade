"""Factory hooks can be installed after the owning object is constructed."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from research_system.api.app import create_app
from research_system.api.config import ApiConfig
from research_system.api.dependencies import ApiRuntimeState
from research_system.strategies import MutationReplay


class HostRuntime(ApiRuntimeState):
    """A host may extend the application state with its own services."""


@pytest.mark.parametrize("with_bindings", [False, True])
def test_late_factory_bindings_and_shutdown(
    monkeypatch: pytest.MonkeyPatch, with_bindings: bool
) -> None:
    module = import_module("research_system.api.app")
    for name in (
        "MemoryExpirationScheduler",
        "ensure_workspace_layout",
        "configure_telemetry",
        "shutdown_telemetry",
    ):
        monkeypatch.setattr(module, name, Mock())
    events: list[str] = []
    runs = SimpleNamespace()
    market = SimpleNamespace()
    finance = SimpleNamespace()
    completed = Mock()

    def chat_service(settings: object) -> object:
        def bind(callback: object) -> None:
            assert callback is completed
            events.append("chat")

        if with_bindings:
            runs.bind_chat_completion = bind
        return SimpleNamespace(record_run_completion=completed)

    def market_data(settings: object, database: object) -> object:
        def bind_center(service: object) -> None:
            assert service is market
            events.append("center")

        if with_bindings:
            runs.bind_report_inputs = lambda inputs: events.append("report")
            finance.bind_market_data_center = bind_center
            market.start = lambda: events.append("recovery")
        return market

    app = create_app(
        settings=Mock(memory_expiration_interval_seconds=60),
        api_config=ApiConfig(api_token="offline"),
        agent_os_factory=Mock(return_value=SimpleNamespace(memory=object())),
        run_service_factory=lambda _: runs,
        fund_holding_report_factory=lambda *args: None,
        chat_service_factory=chat_service,
        event_source_factory=lambda *args: object(),
        finance_market_data_factory=lambda _: finance,
        market_data_center_factory=market_data,
        paper_trading_factory=lambda *args: object(),
        strategy_service_factory=lambda _: SimpleNamespace(database=object()),
        signal_engine_factory=lambda _: object(),
        strategy_backtesting_factory=lambda *args: object(),
        strategy_verification_factory=lambda _: object(),
        strategy_paper_execution_factory=lambda *args: object(),
    )
    with TestClient(app) as client:
        assert app.state.api_runtime.market_data_center is market
        runtime = app.state.api_runtime
        if with_bindings:
            runtime = HostRuntime(**vars(runtime))
            app.state.api_runtime = runtime
        replay = Mock()
        replay.reserve.return_value = MutationReplay(
            201, {"version": 1}, {"etag": "v1"}
        )
        runtime.api_idempotency = replay
        response = client.post(
            "/api/v2/finance/strategies",
            headers={"Idempotency-Key": "example", "Authorization": "Bearer offline"},
            json={},
        )
        assert response.status_code == 201
        assert response.json() == {"version": 1}
        replay.reserve.assert_called_once()
        events.append("ready")
        market.close = lambda: events.append("close market")
        runs.close = lambda: events.append("close runs")
    expected = ["chat", "report", "center", "recovery"] if with_bindings else []
    assert events == [*expected, "ready", "close market", "close runs"]
