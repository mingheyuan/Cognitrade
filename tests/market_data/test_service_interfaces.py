"""Configuration and proxy choices at the market-service boundary."""

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from research_system.configuration import Settings
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.service_interfaces import (
    automatic_collection_enabled,
    collection_concurrency,
    deferred_fund_submit,
    fund_local_date,
)
from research_system.persistence.database import StrategyDatabase
from tests.market_data.pit_fixtures import AS_OF, NOW


def test_concrete_settings(tmp_path: Path) -> None:
    settings = Settings.from_env(tmp_path).model_copy(
        update={
            "market_data_auto_collection_enabled": True,
            "market_data_collection_concurrency": 3,
        }
    )
    assert automatic_collection_enabled(settings) is True
    assert collection_concurrency(settings) == 3


def test_external_config_missing_fields_and_unparsed_overrides() -> None:
    assert not automatic_collection_enabled(SimpleNamespace())
    assert collection_concurrency(SimpleNamespace()) == 5
    options = SimpleNamespace(
        market_data_collection_concurrency="2", market_data_auto_collection_enabled=1
    )
    assert automatic_collection_enabled(options)
    assert collection_concurrency(options) == "2"


def test_fund_date_uses_the_real_coordinator_clock() -> None:
    db = StrategyDatabase("sqlite://")
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: NOW)
    try:
        assert fund_local_date(coordinator) == AS_OF
        assert deferred_fund_submit(coordinator) == coordinator.submit
    finally:
        coordinator.close()
        db.close()


def test_proxy_can_supply_a_clock_and_submit_separately() -> None:
    calls: list[str] = []
    proxy = SimpleNamespace(_local_today=lambda: AS_OF, submit=calls.append)
    assert fund_local_date(proxy) == AS_OF
    submit = deferred_fund_submit(proxy)
    assert submit is not None
    assert calls == []
    submit("job")
    assert calls == ["job"]


def test_proxy_without_deferred_submission_uses_shanghai_date() -> None:
    proxy = SimpleNamespace()
    assert deferred_fund_submit(proxy) is None
    with patch("research_system.market_data.service_interfaces.datetime") as clock:
        clock.now.return_value.date.return_value = date(2026, 9, 1)
        assert fund_local_date(proxy) == date(2026, 9, 1)
        assert clock.now.call_args.args[0].key == "Asia/Shanghai"
