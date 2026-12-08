"""Application factory, resource lifecycle, and HTTP logging."""

import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

from app.api.v1.router import router
from app.backtesting.jobs import BacktestJobManager
from app.core.config import Settings, load_settings
from app.core.logging import configure_logging
from app.infrastructure.database import Database
from app.infrastructure.persistence.backfill_repository import BackfillRepository
from app.infrastructure.persistence.backtest_repository import BacktestRepository
from app.infrastructure.persistence.runtime_repository import RuntimeRepository
from app.market_data.candles.backfill import HistoricalBackfillManager
from app.market_data.service import create_market_data_service
from app.runtime_control.controller import RuntimeAction, RuntimeController
from app.scanner.runtime import create_scanner
from app.signals.recorder import create_signal_recorder

logger = logging.getLogger(__name__)


def _is_backtest_path(request: Request) -> bool:
    path: str = request.scope.get("path", request.url.path)
    root_path: str = request.scope.get("root_path", "")
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        path = path[len(root_path) :] or "/"
    return path == "/api/v1/admin/backtests" or path.startswith("/api/v1/admin/backtests/")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        database = Database(settings)
        app.state.database = database
        backtest_manager: BacktestJobManager | None = None
        backfill_manager: HistoricalBackfillManager | None = None
        if settings.backtesting_enabled and settings.admin_api_enabled:
            backtest_manager = BacktestJobManager(
                BacktestRepository(database.session_factory),
                max_intervals=settings.backtesting_max_intervals,
            )
            app.state.backtest_job_manager = backtest_manager
        if settings.historical_backfill_enabled and settings.admin_api_enabled:
            from app.market_data.providers.bitvavo import (
                create_bitvavo_historical_candle_provider,
            )

            backfill_manager = HistoricalBackfillManager(
                BackfillRepository(database.session_factory),
                create_bitvavo_historical_candle_provider(settings, database.session_factory),
                settlement_seconds=settings.historical_backfill_settlement_seconds,
                request_interval_seconds=settings.historical_backfill_request_interval_seconds,
                rate_limit_cooldown_seconds=settings.bitvavo_rate_limit_cooldown_seconds,
            )
            app.state.candle_backfill_manager = backfill_manager
        if settings.paper_trading_api_enabled:
            from app.paper_trading.runtime import create_paper_gateway

            app.state.paper_gateway = create_paper_gateway(settings, database.session_factory)
        live_runtime = None
        if settings.live_trading_api_enabled:
            from app.live_trading.runtime import create_live_runtime

            live_runtime = create_live_runtime(settings, database.session_factory)
            app.state.live_gateway = live_runtime.gateway
        market_data = create_market_data_service(settings, database.session_factory)
        app.state.market_data = market_data
        scanner = create_scanner(settings, database.session_factory, market_data)
        app.state.scanner = scanner
        recorder = (
            create_signal_recorder(settings, scanner, database.session_factory)
            if settings.signal_persistence_enabled
            else None
        )
        if recorder is not None:
            app.state.signal_recorder = recorder
        allowed = {
            "market_data_stream": settings.bitvavo_enabled,
            "candle_aggregation": settings.candle_aggregation_enabled,
            "market_scanner": settings.market_scanner_enabled,
            "signal_persistence": settings.signal_persistence_enabled,
            "paper_trading": settings.paper_trading_api_enabled,
        }
        operations: dict[str, RuntimeAction | None] = {
            "market_data_stream": (
                RuntimeAction(market_data.start_providers, market_data.stop_providers)
                if settings.bitvavo_enabled
                else None
            ),
            "candle_aggregation": (
                RuntimeAction(market_data.start_aggregation, market_data.stop_aggregation)
                if settings.candle_aggregation_enabled
                else None
            ),
            "market_scanner": (
                RuntimeAction(scanner.start, scanner.stop)
                if settings.market_scanner_enabled
                else None
            ),
            "signal_persistence": (
                RuntimeAction(recorder.start, recorder.stop) if recorder is not None else None
            ),
            "paper_trading": None,
        }
        runtime_controller = RuntimeController(
            RuntimeRepository(database.session_factory), allowed, operations
        )
        app.state.runtime_controller = runtime_controller
        logger.info(
            "Application started",
            extra={"event": "application_started", "environment": settings.app_environment},
        )
        try:
            if backtest_manager is not None:
                await backtest_manager.startup()
            if backfill_manager is not None:
                await backfill_manager.startup()
            await runtime_controller.initialize()
            if live_runtime is not None:
                # Recovery runs before the first request is served (B-08).
                await live_runtime.start()
            yield
        finally:
            if backtest_manager is not None:
                await backtest_manager.shutdown()
                del app.state.backtest_job_manager
            if backfill_manager is not None:
                await backfill_manager.shutdown()
                del app.state.candle_backfill_manager
            await runtime_controller.shutdown()
            await market_data.stop()
            del app.state.runtime_controller
            if recorder is not None:
                del app.state.signal_recorder
            del app.state.scanner
            del app.state.market_data
            if settings.paper_trading_api_enabled:
                del app.state.paper_gateway
            if live_runtime is not None:
                await live_runtime.stop()
                del app.state.live_gateway
            await database.dispose()
            del app.state.database
            logger.info("Application stopped", extra={"event": "application_stopped"})

    development = settings.app_environment == "Development"
    app = FastAPI(
        title="ScalpAI API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if development else None,
        redoc_url="/redoc" if development else None,
        openapi_url="/openapi.json" if development else None,
    )
    app.state.settings = settings
    app.include_router(router)
    if settings.realtime_events_enabled:
        from app.api.v1 import events

        app.include_router(events.router, tags=["realtime"])
    if settings.paper_trading_api_enabled:
        from app.api.v1 import paper

        app.include_router(paper.router)
        for error_type in paper.ERROR_TYPES:
            app.add_exception_handler(error_type, paper.paper_error)
        app.add_exception_handler(Exception, paper.internal_error)

        @app.exception_handler(RequestValidationError)
        async def validation_error(request: Request, exc: RequestValidationError) -> Response:
            if settings.backtesting_enabled and _is_backtest_path(request):
                return JSONResponse(
                    {"detail": {"code": "invalid_request"}},
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                )
            if paper.is_paper_path(request):
                return await paper.paper_validation_error(request, exc)
            return await request_validation_exception_handler(request, exc)

        @app.middleware("http")
        async def paper_boundary(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if not paper.is_paper_path(request):
                return await call_next(request)

            try:
                await paper.require_operator(request, await paper.bearer(request))
            except HTTPException as exc:
                return JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers={**(exc.headers or {}), "Cache-Control": "no-store"},
                )
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response

    if settings.live_trading_api_enabled:
        from app.api.v1 import live

        app.include_router(live.router)

        @app.middleware("http")
        async def live_boundary(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if not live.is_live_path(request):
                return await call_next(request)
            # Authenticate before routing, so unauthenticated callers learn nothing.
            try:
                await live.require_operator(request, await live.bearer(request))
            except HTTPException as exc:
                return JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers={**(exc.headers or {}), **live.NO_STORE},
                )
            try:
                response = await call_next(request)
            except Exception as exc:
                logger.error(
                    "Live request failed",
                    extra={"event": "live.request_failed", "error_type": type(exc).__name__},
                )
                return PlainTextResponse(
                    "Internal Server Error", status_code=500, headers=live.NO_STORE
                )
            response.headers["Cache-Control"] = "no-store"
            return response

    if settings.admin_api_enabled:
        from app.api.v1 import admin

        app.include_router(admin.router)
        if settings.historical_backfill_enabled:
            from app.api.v1.admin_candle_backfills import router as backfill_router

            app.include_router(backfill_router)
        if settings.backtesting_enabled:
            from app.api.v1.admin_backtests import router as backtest_router

            app.include_router(backtest_router)
        if not settings.paper_trading_api_enabled:

            @app.exception_handler(Exception)
            async def admin_internal_error(request: Request, exc: Exception) -> Response:
                logger.error(
                    "Unhandled request failure",
                    extra={
                        "event": "request.failed",
                        "error_type": type(exc).__name__,
                    },
                )
                headers = {"Cache-Control": "no-store"} if admin.is_admin_path(request) else {}
                return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)

        @app.middleware("http")
        async def admin_boundary(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if not admin.is_admin_path(request):
                return await call_next(request)
            expected = settings.admin_api_token
            authorization = request.headers.get("authorization", "")
            scheme, _, supplied = authorization.partition(" ")
            if (
                expected is None
                or scheme.lower() != "bearer"
                or not supplied
                or not secrets.compare_digest(
                    supplied.encode("utf-8"), expected.get_secret_value().encode("utf-8")
                )
            ):
                return JSONResponse(
                    {"detail": "Administrator authentication required"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": "Bearer",
                        "Cache-Control": "no-store",
                    },
                )
            try:
                response = await call_next(request)
            except Exception as exc:
                logger.error(
                    "Runtime administration request failed",
                    extra={
                        "event": "runtime.admin_request_failed",
                        "error_type": type(exc).__name__,
                    },
                )
                return PlainTextResponse(
                    "Internal Server Error",
                    status_code=500,
                    headers={"Cache-Control": "no-store"},
                )
            response.headers["Cache-Control"] = "no-store"
            return response

    if settings.backtesting_enabled and not settings.paper_trading_api_enabled:

        @app.exception_handler(RequestValidationError)
        async def backtest_validation_error(
            request: Request, exc: RequestValidationError
        ) -> Response:
            if _is_backtest_path(request):
                return JSONResponse(
                    {"detail": {"code": "invalid_request"}},
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                )
            return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def log_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid4().hex
        request.state.request_id = request_id
        started = perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            status_code = response.status_code
            return response
        finally:
            logger.log(
                logging.ERROR if status_code >= 500 else logging.INFO,
                "HTTP request completed",
                extra={
                    "event": "http_request",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                },
            )

    return app
