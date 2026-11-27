from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.application import create_app
from app.core.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        app_environment="Development",
        log_level="INFO",
        database_host="localhost",
        database_port=5432,
        database_name="unit_test",
        database_user="unit_test",
        database_password=SecretStr("unit-test-not-a-real-credential"),
    )


@pytest.fixture
def app(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr("app.application.configure_logging", MagicMock())
    return create_app(settings)


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client
