"""Application factory, resource lifecycle, and HTTP logging."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request, Response

from app.api.v1.router import router
from app.core.config import Settings, load_settings
from app.core.logging import configure_logging
from app.infrastructure.database import Database
from app.market_data.service import create_market_data_service
from app.scanner.runtime import create_scanner
from app.signals.recorder import create_signal_recorder

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        database = Database(settings)
        app.state.database = database
        market_data = create_market_data_service(settings, database.session_factory)
        app.state.market_data = market_data
        scanner = create_scanner(settings, database.session_factory, market_data)
        app.state.scanner = scanner
        recorder = create_signal_recorder(settings, scanner, database.session_factory)
        app.state.signal_recorder = recorder
        logger.info(
            "Application started",
            extra={"event": "application_started", "environment": settings.app_environment},
        )
        try:
            # Providers connect in the background; startup never waits for an exchange.
            await market_data.start()
            await scanner.start()
            await recorder.start()
            yield
        finally:
            try:
                await recorder.stop()
            finally:
                del app.state.signal_recorder
                try:
                    await scanner.stop()
                finally:
                    del app.state.scanner
                    try:
                        await market_data.stop()
                    finally:
                        del app.state.market_data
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
