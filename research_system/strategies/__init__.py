from typing import TYPE_CHECKING

from research_system.strategies.contracts import (
    FORMAL_FACTOR_CATALOG,
    BacktestMode,
    SignalState,
    StrategyDocumentV1,
    StrategyLifecycle,
    strategy_content_hash,
)
from research_system.strategies.database import StrategyDatabase, resolve_database_url
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.factors import summarize_uzi_factor_collection
from research_system.strategies.idempotency import (
    ApiMutationIdempotencyService,
    MutationReplay,
    MutationReservation,
)
from research_system.strategies.service import (
    OwnerScope,
    StrategyService,
    normalize_strategy_code,
    owner_scope,
)

if TYPE_CHECKING:
    from research_system.strategies.backtesting.market_data_gateway import (
        MarketDataGateway,
    )
    from research_system.strategies.backtesting.service import StrategyBacktestService
    from research_system.strategies.orchestration import ReportOrchestrationService
    from research_system.strategies.paper_execution import StrategyPaperExecutionService
    from research_system.strategies.runtime_pins import deployed_workflow_pins
    from research_system.strategies.signals import SignalEngineService
    from research_system.strategies.verification import StrategyVerificationService

__all__ = [
    "FORMAL_FACTOR_CATALOG",
    "ApiMutationIdempotencyService",
    "BacktestMode",
    "MarketDataGateway",
    "MutationReplay",
    "MutationReservation",
    "OwnerScope",
    "ReportOrchestrationService",
    "SignalEngineService",
    "SignalState",
    "StrategyBacktestService",
    "StrategyDatabase",
    "StrategyDocumentV1",
    "StrategyDomainError",
    "StrategyLifecycle",
    "StrategyPaperExecutionService",
    "StrategyService",
    "StrategyVerificationService",
    "deployed_workflow_pins",
    "normalize_strategy_code",
    "owner_scope",
    "resolve_database_url",
    "strategy_content_hash",
    "summarize_uzi_factor_collection",
]


def __getattr__(name: str) -> object:
    # Service construction depends on models imported from this package.
    if name == "MarketDataGateway":
        from research_system.strategies.backtesting.market_data_gateway import (
            MarketDataGateway,
        )

        return MarketDataGateway
    if name == "StrategyBacktestService":
        from research_system.strategies.backtesting.service import (
            StrategyBacktestService,
        )

        return StrategyBacktestService
    if name == "ReportOrchestrationService":
        from research_system.strategies.orchestration import ReportOrchestrationService

        return ReportOrchestrationService
    if name == "StrategyPaperExecutionService":
        from research_system.strategies.paper_execution import (
            StrategyPaperExecutionService,
        )

        return StrategyPaperExecutionService
    if name == "deployed_workflow_pins":
        from research_system.strategies.runtime_pins import deployed_workflow_pins

        return deployed_workflow_pins
    if name == "SignalEngineService":
        from research_system.strategies.signals import SignalEngineService

        return SignalEngineService
    if name == "StrategyVerificationService":
        from research_system.strategies.verification import StrategyVerificationService

        return StrategyVerificationService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
