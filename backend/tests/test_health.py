import json
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application import create_app
from app.core.config import Settings
from app.core.logging import JsonFormatter
from app.infrastructure.database import get_database_session


@pytest.fixture
def database_session(app: FastAPI) -> Iterator[MagicMock]:
    session = MagicMock(spec=AsyncSession)
    app.dependency_overrides[get_database_session] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.pop(get_database_session, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/health/live", "/api/v1/health"])
async def test_liveness_does_not_access_database(
    client: AsyncClient, database_session: MagicMock, path: str
) -> None:
    database_session.execute.side_effect = AssertionError("Liveness must not query the database")
    response = await client.get(path)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    database_session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/health/ready", "/api/v1/ready"])
async def test_readiness_checks_database(
    client: AsyncClient, database_session: MagicMock, path: str
) -> None:
    response = await client.get(path)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    database_session.execute.assert_awaited_once()
    assert str(database_session.execute.await_args.args[0]) == "SELECT 1"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [OSError, SQLAlchemyError, TimeoutError])
async def test_readiness_reports_failure_without_secrets(
    client: AsyncClient,
    database_session: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
) -> None:
    database_session.execute.side_effect = error_type("sensitive-value")
    response = await client.get("/api/v1/health/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert "sensitive-value" not in response.text
    logs = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert "sensitive-value" not in logs
    assert error_type.__name__ in logs


@pytest.mark.asyncio
async def test_development_openapi_documents_health_endpoints(client: AsyncClient) -> None:
    response = await client.get("/openapi.json")

    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "get" in paths["/api/v1/health/live"]
    assert "503" in paths["/api/v1/health/ready"]["get"]["responses"]
    assert (await client.get("/docs")).status_code == 200


@pytest.mark.asyncio
async def test_production_disables_documentation(settings: Settings, app: FastAPI) -> None:
    production = create_app(settings.model_copy(update={"app_environment": "Production"}))
    async with production.router.lifespan_context(production):
        async with AsyncClient(
            transport=ASGITransport(app=production), base_url="http://testserver"
        ) as client:
            for path in ("/docs", "/redoc", "/openapi.json"):
                assert (await client.get(path)).status_code == 404


@pytest.mark.asyncio
async def test_request_logging_omits_query_secrets(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    response = await client.get("/api/v1/health/live?api_key=sensitive-value")
    records = [
        record for record in caplog.records if getattr(record, "event", None) == "http_request"
    ]
    payload = json.loads(JsonFormatter().format(records[-1]))

    assert payload["request_id"] == response.headers["X-Request-ID"]
    assert payload["path"] == "/api/v1/health/live"
    assert payload["status_code"] == 200
    assert "sensitive-value" not in json.dumps(payload)
