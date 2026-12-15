"""Optional settings and scheduling capabilities of injected service dependencies."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import overload
from zoneinfo import ZoneInfo

from research_system.configuration import Settings
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def automatic_collection_enabled(settings: object) -> bool:
    if type(settings) is Settings:
        return settings.market_data_auto_collection_enabled
    # External configurations can omit scheduling settings entirely.
    return bool(getattr(settings, "market_data_auto_collection_enabled", False))


@overload
def collection_concurrency(settings: Settings) -> int: ...


@overload
def collection_concurrency(settings: object) -> object: ...


def collection_concurrency(settings: object) -> object:
    if type(settings) is Settings:
        return settings.market_data_collection_concurrency
    # A collection request parses the value, while subscriptions receive it as supplied.
    return getattr(settings, "market_data_collection_concurrency", 5)


def fund_local_date(coordinator: object) -> date:
    if type(coordinator) is FundHoldingCollectionCoordinator:
        return coordinator._local_today()
    # A proxy without the coordinator's clock uses Shanghai's current date.
    today = getattr(coordinator, "_local_today", None)
    if callable(today):
        local_date: date = today()
        return local_date
    return datetime.now(_SHANGHAI_TZ).date()


def deferred_fund_submit(coordinator: object) -> Callable[[str], object] | None:
    if type(coordinator) is FundHoldingCollectionCoordinator:
        return coordinator.submit
    # Providers without a separate submit operation launch jobs during creation.
    submit = getattr(coordinator, "submit", None)
    return submit if callable(submit) else None
