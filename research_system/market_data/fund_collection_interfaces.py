"""Optional capabilities of injected equity coordinators and fund snapshot loaders."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date
from inspect import Parameter, signature
from typing import Protocol, TypedDict

from research_system.common.records import parse_required_mapping
from research_system.market_data.collection import MarketDataCollectionCoordinator
from research_system.market_data.fund_collection_jobs import FundExpansionFailure
from research_system.runtime.domain_packs.providers import Cancellation


class CancelChild(Protocol):
    def __call__(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
    ) -> object: ...


def child_cancellation(equity: object) -> CancelChild | None:
    # Injected proxies, including subclasses, need not implement cancellation.
    if type(equity) is MarketDataCollectionCoordinator:
        return equity.cancel
    cancel = getattr(equity, "cancel", None)
    return cancel if callable(cancel) else None


def resume_external_children(equity: object, child_ids: Iterable[str]) -> int:
    # A proxy can override recovery or expose it only on the delegated coordinator.
    resume = getattr(equity, "resume_agent_recovery_jobs", None)
    if not callable(resume):
        delegate = getattr(equity, "delegate", None)
        if type(delegate) is MarketDataCollectionCoordinator:
            return delegate.resume_agent_recovery_jobs(list(dict.fromkeys(child_ids)))
        resume = getattr(delegate, "resume_agent_recovery_jobs", None)
    if not callable(resume):
        return 0
    return int(resume(list(dict.fromkeys(child_ids))) or 0)


def archive_enabled(equity: object) -> bool:
    if type(equity) is MarketDataCollectionCoordinator:
        return equity.research_archive_enabled
    # External coordinators that only supply structured rows have no archive option.
    return bool(getattr(equity, "research_archive_enabled", False))


class CurrentHoldingsQuery(TypedDict):
    query: str
    fund_codes: list[str]
    fund_category: None
    candidate_pool_size: int
    investment_cycle: str


class HistoricalHoldingsQuery(TypedDict):
    query: str
    fund_code: str
    as_of_date: date
    investment_cycle: str


def historical_loader(loader: object) -> Callable[..., object]:
    # Third-party loaders may support current holdings only.
    call: object = getattr(loader, "run_holdings_as_of", None)
    if not callable(call):
        raise FundExpansionFailure(
            "fund_historical_pit_unavailable",
            "历史日没有已落库快照，且基金数据源不支持带公告证据的历史重建",
            provider_status="pit_not_supported",
            retryable=False,
        )
    return call


def current_loader(loader: object) -> Callable[..., object]:
    # An external loader may be a function or supply a run method.
    run = getattr(loader, "run", None)
    call: object = run if callable(run) else loader
    if not callable(call):
        raise TypeError("fund_snapshot_loader must be callable or expose run()")
    return call


def load_external_holdings(
    call: Callable[..., object],
    cancellation: Cancellation,
    error_message: str,
    **arguments: object,
) -> Mapping[str, object]:
    try:
        parameters = tuple(signature(call).parameters.values())
    except (TypeError, ValueError):
        # An opaque extension callable accepted only the original request arguments.
        parameters = ()
    if any(
        parameter.name == "cancellation" or parameter.kind == Parameter.VAR_KEYWORD
        for parameter in parameters
    ):
        arguments["cancellation"] = cancellation
    return parse_required_mapping(call(**arguments), lambda: TypeError(error_message))
