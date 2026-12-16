from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.middleware.base import RequestResponseEndpoint

from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.api.chat_service import ChatService
from research_system.api.config import ApiConfig
from research_system.api.dependencies import (
    ApiPrincipal,
    ApiRuntimeState,
    authenticate_principal,
    require_principal,
)
from research_system.api.errors import ApiError, install_exception_handlers
from research_system.api.finance_market_data_service import FinanceMarketDataService
from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.api.paper_trading_service import PaperTradingService
from research_system.api.routes import (
    admin,
    chat,
    dashboard,
    finance,
    fund_holding_reports,
    market_data_center,
    report_signals,
    runs,
    strategies,
    strategy_backtests,
    strategy_paper,
    strategy_verifications,
    system,
)
from research_system.api.sse import RunEventSource
from research_system.market_data import (
    DatabaseReportInputGateway,
    MarketDataCenterService,
    ReportInputService,
)
from research_system.runtime import (
    AgentOS,
    Settings,
    configure_telemetry,
    ensure_workspace_layout,
    generate_ulid,
    shutdown_telemetry,
)
from research_system.services import MemoryExpirationScheduler
from research_system.strategies import (
    ApiMutationIdempotencyService,
    MarketDataGateway,
    MutationReplay,
    MutationReservation,
    OwnerScope,
    ReportOrchestrationService,
    SignalEngineService,
    StrategyBacktestService,
    StrategyDatabase,
    StrategyDomainError,
    StrategyPaperExecutionService,
    StrategyService,
    StrategyVerificationService,
    owner_scope,
    resolve_database_url,
)

LOGGER = logging.getLogger(__name__)
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]


class LocalizedCORSMiddleware(CORSMiddleware):
    """Keep Starlette's CORS failures consistent with the Chinese API surface."""

    def preflight_response(self, request_headers: Headers) -> Response:
        response = super().preflight_response(request_headers)
        if response.status_code >= 400:
            response.body = "CORS 预检请求不符合允许策略".encode("utf-8")
            response.headers["content-length"] = str(len(response.body))
        return response


async def _call_with_idempotency(request: Request, call_next: RequestResponseEndpoint) -> Response:
    key = str(request.headers.get("Idempotency-Key") or "").strip()
    if (
        not key
        or request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}
        or not request.url.path.startswith("/api/v2/finance")
    ):
        return await call_next(request)
    # Starlette state can be empty before startup, or supplied by an ASGI host.
    runtime = getattr(request.app.state, "api_runtime", None)
    service = (
        runtime.api_idempotency
        if type(runtime) is ApiRuntimeState
        else getattr(runtime, "api_idempotency", None)
    )
    principal = _idempotency_principal(request, runtime)
    if service is None or principal is None:
        return await call_next(request)

    body = await request.body()
    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    digest = hashlib.sha256()
    digest.update(request.method.upper().encode("ascii"))
    digest.update(b"\0")
    digest.update(target.encode("utf-8"))
    digest.update(b"\0")
    digest.update(body)
    scope = owner_scope(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        actor_id=principal.actor_id,
    )
    try:
        reservation = await run_in_threadpool(
            service.reserve,
            scope,
            idempotency_key=key,
            method=request.method.upper(),
            request_target=target,
            request_hash=digest.hexdigest(),
        )
    except StrategyDomainError as exc:
        return _idempotency_error_response(request, exc)
    if isinstance(reservation, MutationReplay):
        headers = {**reservation.headers, "Idempotent-Replay": "true"}
        return JSONResponse(
            status_code=reservation.status_code,
            content=reservation.payload,
            headers=headers,
        )
    assert isinstance(reservation, MutationReservation)

    async with AsyncExitStack() as rollback:
        rollback.push_async_callback(_release_idempotency, service, scope, reservation)
        response = await call_next(request)
        rollback.pop_all()
    return await _persist_mutation_response(response, service, scope, reservation, target)


class _ResponseStream(Protocol):
    body_iterator: AsyncIterator[bytes]


async def _persist_mutation_response(
    response: Response,
    service: ApiMutationIdempotencyService,
    scope: OwnerScope,
    reservation: MutationReservation,
    target: str,
) -> Response:
    # Starlette's middleware call_next returns the downstream body as a stream.
    stream = cast(_ResponseStream, response).body_iterator
    response_body = b"".join([chunk async for chunk in stream])
    response_headers = dict(response.headers)
    rebuilt = Response(
        content=response_body,
        status_code=response.status_code,
        headers=response_headers,
        background=response.background,
    )
    if not 200 <= response.status_code < 300:
        await _release_idempotency(service, scope, reservation)
        return rebuilt
    if "application/json" not in str(response.headers.get("content-type") or ""):
        await _release_idempotency(service, scope, reservation)
        return rebuilt
    try:
        payload = json.loads(response_body.decode("utf-8")) if response_body else None
        retained_headers = {
            name: value
            for name, value in response.headers.items()
            if name.lower() in {"etag", "location"}
        }
        await run_in_threadpool(
            service.complete,
            scope,
            reservation,
            status_code=response.status_code,
            payload=payload,
            headers=retained_headers,
        )
    except (ValueError, SQLAlchemyError, StrategyDomainError):
        LOGGER.exception("Failed to persist API idempotency response for %s", target)
    return rebuilt


def _idempotency_principal(request: Request, runtime: object) -> ApiPrincipal | None:
    if not isinstance(runtime, ApiRuntimeState):
        return None
    credentials = None
    authorization = str(request.headers.get("Authorization") or "").strip()
    if authorization:
        scheme, separator, token = authorization.partition(" ")
        if separator and token.strip():
            credentials = HTTPAuthorizationCredentials(
                scheme=scheme,
                credentials=token.strip(),
            )
    try:
        return authenticate_principal(request, runtime.config, credentials)
    except ApiError:
        # The route's auth dependency owns the original HTTP error.
        LOGGER.debug("Skipping idempotency reservation for an unauthenticated request")
        return None


async def _release_idempotency(
    service: ApiMutationIdempotencyService, scope: OwnerScope, reservation: MutationReservation
) -> None:
    try:
        await run_in_threadpool(service.release, scope, reservation)
    except SQLAlchemyError:
        LOGGER.exception("Failed to release API idempotency reservation %s", reservation.record_id)


def _idempotency_error_response(request: Request, exc: StrategyDomainError) -> JSONResponse:
    request_id = str(getattr(request.state, "request_id", "") or "").strip()
    error: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.details:
        error["details"] = exc.details
    headers = {"Cache-Control": "no-store"}
    if request_id:
        error["request_id"] = request_id
        headers["X-Request-ID"] = request_id
    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=headers)


class _ApiFactories(NamedTuple):
    agent_os: Callable[[Settings], AgentOS]
    run_service: Callable[[AgentOS], Any] | None
    fund_holding_report: Callable[[Settings, AgentOS, Any], Any] | None
    chat_service: Callable[[Settings], Any]
    event_source: Callable[[Settings, ApiConfig], Any]
    finance_market_data: Callable[[Settings], Any]
    market_data_center: Callable[[Settings, Any], Any]
    paper_trading: Callable[[Settings, Any], Any]
    strategy_service: Callable[[Settings], Any]
    signal_engine: Callable[[Any], Any]
    report_orchestration: Callable[[Settings, Any, Any, Any, Any], Any]
    strategy_backtesting: Callable[[Settings, Any, Any], Any]
    strategy_verification: Callable[[Any], Any]
    strategy_paper_execution: Callable[[Any, Any], Any]


def _finance_market_data(settings: Settings) -> FinanceMarketDataService:
    return FinanceMarketDataService(cache_root=settings.workspace_root / "cache")


def _market_center(settings: Settings, database: StrategyDatabase) -> MarketDataCenterService:
    return MarketDataCenterService(database, settings)


def _paper_trading(settings: Settings, market_data: FinanceMarketDataService) -> PaperTradingService:
    return PaperTradingService(
        database_path=settings.workspace_root / "paper_trading" / "paper_trading.sqlite3",
        market_data=market_data,
        enforce_market_hours=settings.paper_trading_enforce_market_hours,
    )


def _strategy_service(settings: Settings) -> StrategyService:
    return StrategyService(
        StrategyDatabase(resolve_database_url(settings)),
        workspace_root=settings.workspace_root,
        auto_bootstrap=settings.cognitrade_database_auto_bootstrap,
        runtime_settings=settings,
    )


def _report_max_workers(database: StrategyDatabase) -> int:
    raw = os.environ.get("COGNITRADE_REPORT_ORCHESTRATION_MAX_WORKERS")
    if raw is not None and raw.strip():
        return max(1, min(int(raw), 4))
    return 1 if database.is_sqlite else 4


def _report_orchestration(
    settings: Settings,
    database: StrategyDatabase,
    run_service: Any,
    holding_reports: Any,
    signal_engine: SignalEngineService,
) -> ReportOrchestrationService:
    return ReportOrchestrationService(
        database,
        run_service=run_service,
        holding_report_service=holding_reports,
        workspace_root=settings.workspace_root,
        max_workers=_report_max_workers(database),
        signal_engine=signal_engine,
        historical_backfill_batch_timeout_seconds=settings.strategy_backfill_batch_timeout_seconds,
    )


def _strategy_backtesting(
    settings: Settings,
    database: StrategyDatabase,
    market_data: FinanceMarketDataService,
) -> StrategyBacktestService:
    return StrategyBacktestService(
        database,
        market_data_gateway=MarketDataGateway(market_data, database=database),
        object_store_root=settings.strategy_object_store_root
        or settings.workspace_root / "strategy_objects",
        max_workers=1 if database.is_sqlite else 4,
    )


def _strategy_paper_execution(
    database: StrategyDatabase, paper_trading: PaperTradingService
) -> StrategyPaperExecutionService:
    return StrategyPaperExecutionService(database, paper_trading=paper_trading)


class _StartedServices:
    """Each lifespan owns its service references even if startup stops partway through."""

    def __init__(self, factories: _ApiFactories, settings: Settings) -> None:
        self.factories = factories
        self.settings = settings
        self.strategies: Any | None = None
        self.market_data: Any | None = None
        self.signals: Any | None = None
        self.verification: Any | None = None
        self.paper_execution: Any | None = None
        self.idempotency: ApiMutationIdempotencyService | None = None
        self.backtesting: Any | None = None
        self.orchestration: Any | None = None
        self.agent_os = factories.agent_os(settings)
        self.scheduler = MemoryExpirationScheduler(
            self.agent_os.memory,
            interval_seconds=settings.memory_expiration_interval_seconds,
        )
        self.runs = (
            factories.run_service(self.agent_os)
            if factories.run_service is not None
            else AgentOSRunService(self.agent_os)
        )
        if factories.fund_holding_report is not None:
            self.holdings = factories.fund_holding_report(settings, self.agent_os, self.runs)
        elif isinstance(self.runs, AgentOSRunService):
            self.holdings = FundHoldingReportService(
                settings=settings,
                agent_os=self.agent_os,
                run_service=self.runs,
            )
        else:
            self.holdings = None

    def _start_database_services(
        self,
        database: StrategyDatabase,
        finance: Any,
        paper_trading: Any,
    ) -> None:
        factories = self.factories
        self.market_data = factories.market_data_center(self.settings, database)
        report_inputs = ReportInputService(
            DatabaseReportInputGateway(database, runtime_settings=self.settings)
        )
        # Injected factories can omit the database bindings or startup hook.
        if type(self.runs) is AgentOSRunService:
            self.runs.bind_report_inputs(report_inputs)
        elif callable(bind_inputs := getattr(self.runs, "bind_report_inputs", None)):
            bind_inputs(report_inputs)
        if type(finance) is FinanceMarketDataService:
            finance.bind_market_data_center(self.market_data)
        elif callable(bind_market := getattr(finance, "bind_market_data_center", None)):
            bind_market(self.market_data)
        # Recovery may consume both bindings immediately.
        if type(self.market_data) is MarketDataCenterService:
            self.market_data.start()
        elif callable(start := getattr(self.market_data, "start", None)):
            start()
        self.signals = factories.signal_engine(database)
        self.verification = factories.strategy_verification(database)
        self.paper_execution = factories.strategy_paper_execution(database, paper_trading)
        self.idempotency = ApiMutationIdempotencyService(database)
        self.backtesting = factories.strategy_backtesting(self.settings, database, finance)
        if self.holdings is not None:
            self.orchestration = factories.report_orchestration(
                self.settings,
                database,
                self.runs,
                self.holdings,
                self.signals,
            )

    def start_runtime(self, root: Path, config: ApiConfig) -> ApiRuntimeState:
        chat_service = self.factories.chat_service(self.settings)
        # An injected run service need not support a completion callback.
        if type(self.runs) is AgentOSRunService:
            self.runs.bind_chat_completion(chat_service.record_run_completion)
        elif callable(bind_chat := getattr(self.runs, "bind_chat_completion", None)):
            bind_chat(chat_service.record_run_completion)
        finance = self.factories.finance_market_data(self.settings)
        paper_trading = self.factories.paper_trading(self.settings, finance)
        self.strategies = self.factories.strategy_service(self.settings)
        # A factory may supply a stateless strategy service.
        database = (
            self.strategies.database
            if type(self.strategies) is StrategyService
            else getattr(self.strategies, "database", None)
        )
        if database is not None:
            self._start_database_services(database, finance, paper_trading)
        return ApiRuntimeState(
            repo_root=root,
            settings=self.settings,
            config=config,
            agent_os=self.agent_os,
            run_service=self.runs,
            fund_holding_reports=self.holdings,
            chat_service=chat_service,
            event_source=self.factories.event_source(self.settings, config),
            finance_market_data=finance,
            market_data_center=self.market_data,
            paper_trading=paper_trading,
            strategies=self.strategies,
            report_orchestration=self.orchestration,
            signal_engine=self.signals,
            strategy_backtesting=self.backtesting,
            strategy_verification=self.verification,
            strategy_paper_execution=self.paper_execution,
            api_idempotency=self.idempotency,
            mutation_lock=asyncio.Lock(),
        )

    def close(self) -> None:
        self.scheduler.stop()
        # A factory can supply a stateless service without a close method.
        for service in (
            self.market_data,
            self.backtesting,
            self.orchestration,
            self.holdings,
            self.runs,
            self.strategies,
        ):
            if service is None:
                continue
            if type(service) in (
                MarketDataCenterService,
                StrategyBacktestService,
                ReportOrchestrationService,
                FundHoldingReportService,
                AgentOSRunService,
                StrategyService,
            ):
                service.close()
            elif callable(close := getattr(service, "close", None)):
                close()
        shutdown_telemetry()


def _install_middleware(application: FastAPI, config: ApiConfig) -> None:
    application.add_middleware(
        LocalizedCORSMiddleware,
        allow_origins=list(config.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Last-Event-ID",
            "X-Request-ID",
            "X-User-ID",
            "X-Tenant-ID",
            "If-Match",
            "Idempotency-Key",
        ],
        expose_headers=[
            "X-Request-ID",
            "Content-Disposition",
            "X-Cognitrade-Source-Artifact-Count",
            "X-Cognitrade-Report-Count",
            "Idempotent-Replay",
        ],
    )

    @application.middleware("http")
    async def attach_request_id(request: Request, call_next: RequestResponseEndpoint) -> Response:
        supplied = str(request.headers.get("X-Request-ID") or "").strip()
        request_id = supplied if _REQUEST_ID_PATTERN.fullmatch(supplied) else generate_ulid()
        request.state.request_id = request_id
        response = await _call_with_idempotency(request, call_next)
        response.headers["X-Request-ID"] = request_id
        if request.url.path.startswith(("/api/v1", "/api/v2")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def _install_routes(application: FastAPI) -> None:
    install_exception_handlers(application)

    versioned = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(require_principal)],
    )
    versioned.include_router(runs.router)
    versioned.include_router(fund_holding_reports.router)
    versioned.include_router(chat.router)
    versioned.include_router(admin.router)
    versioned.include_router(dashboard.router)
    versioned.include_router(system.router)
    application.include_router(versioned)
    finance_v2 = APIRouter(
        prefix="/api/v2",
        dependencies=[Depends(require_principal)],
    )
    # Register static market-data-center routes before the legacy
    # ``/finance/market-data/{symbol}`` path to avoid dynamic-path capture.
    finance_v2.include_router(market_data_center.router)
    finance_v2.include_router(finance.router)
    finance_v2.include_router(strategies.router)
    finance_v2.include_router(report_signals.router)
    finance_v2.include_router(strategy_backtests.router)
    finance_v2.include_router(strategy_verifications.router)
    finance_v2.include_router(strategy_paper.router)
    application.include_router(finance_v2)


def create_app(
    *,
    settings: Settings | None = None,
    api_config: ApiConfig | None = None,
    agent_os_factory: Callable[[Settings], AgentOS] | None = None,
    run_service_factory: Callable[[AgentOS], Any] | None = None,
    fund_holding_report_factory: Callable[[Settings, AgentOS, Any], Any] | None = None,
    chat_service_factory: Callable[[Settings], Any] | None = None,
    event_source_factory: Callable[[Settings, ApiConfig], Any] | None = None,
    finance_market_data_factory: Callable[[Settings], Any] | None = None,
    market_data_center_factory: Callable[[Settings, Any], Any] | None = None,
    paper_trading_factory: Callable[[Settings, Any], Any] | None = None,
    strategy_service_factory: Callable[[Settings], Any] | None = None,
    signal_engine_factory: Callable[[Any], Any] | None = None,
    report_orchestration_factory: Callable[[Settings, Any, Any, Any, Any], Any] | None = None,
    strategy_backtesting_factory: Callable[[Settings, Any, Any], Any] | None = None,
    strategy_verification_factory: Callable[[Any], Any] | None = None,
    strategy_paper_execution_factory: Callable[[Any, Any], Any] | None = None,
    repo_root: Path | None = None,
) -> FastAPI:
    resolved_repo_root = (repo_root or _DEFAULT_REPO_ROOT).resolve()
    resolved_api_config = api_config or ApiConfig.from_env(resolved_repo_root)
    factories = _ApiFactories(
        agent_os=agent_os_factory or AgentOS,
        run_service=run_service_factory,
        fund_holding_report=fund_holding_report_factory,
        chat_service=chat_service_factory or ChatService,
        event_source=event_source_factory or RunEventSource,
        finance_market_data=finance_market_data_factory or _finance_market_data,
        market_data_center=market_data_center_factory or _market_center,
        paper_trading=paper_trading_factory or _paper_trading,
        strategy_service=strategy_service_factory or _strategy_service,
        signal_engine=signal_engine_factory or SignalEngineService,
        report_orchestration=report_orchestration_factory or _report_orchestration,
        strategy_backtesting=strategy_backtesting_factory or _strategy_backtesting,
        strategy_verification=strategy_verification_factory or StrategyVerificationService,
        strategy_paper_execution=strategy_paper_execution_factory or _strategy_paper_execution,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        effective_settings = settings or Settings.from_env(resolved_repo_root)
        effective_settings.validate()
        resolved_api_config.validate()
        ensure_workspace_layout(effective_settings)
        configure_telemetry()

        services = _StartedServices(factories, effective_settings)
        services.scheduler.start()
        try:
            application.state.api_runtime = services.start_runtime(resolved_repo_root, resolved_api_config)
            if not resolved_api_config.authentication_enabled:
                LOGGER.warning("Cognitrade API authentication is disabled for local development")
            yield
        finally:
            application.state.api_runtime = None
            services.close()

    application = FastAPI(
        title="Cognitrade API",
        description="A-share multi-agent research runtime HTTP adapter",
        version="1.0.0",
        lifespan=lifespan,
    )
    _install_middleware(application, resolved_api_config)
    _install_routes(application)
    return application


app = create_app()


__all__ = ["app", "create_app"]
