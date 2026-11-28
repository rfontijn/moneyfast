from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request

from app.application import create_app
from app.core.config import Settings, get_settings
from app.infrastructure.database import Database, get_database
from app.market_data.service import get_market_data_service
from app.scanner.runtime import get_scanner


@pytest.mark.asyncio
async def test_startup_initializes_dependencies_and_shutdown_disposes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = MagicMock(spec=Database)
    database.dispose = AsyncMock()
    database.session_factory = MagicMock()
    logging_setup = MagicMock()
    monkeypatch.setattr("app.application.Database", lambda configuration: database)
    monkeypatch.setattr("app.application.configure_logging", logging_setup)
    app = create_app(settings)
    request = Request({"type": "http", "app": app})

    async with app.router.lifespan_context(app):
        assert get_settings(request) is settings
        assert get_database(request) is database
        assert get_market_data_service(request).providers == ()
        assert get_scanner(request).status().enabled is False
        logging_setup.assert_called_once_with("INFO")

    database.dispose.assert_awaited_once()
    assert not hasattr(app.state, "market_data")
    assert not hasattr(app.state, "scanner")
    with pytest.raises(RuntimeError, match="not been initialized"):
        get_database(request)


@pytest.mark.asyncio
async def test_scanner_lifecycle_is_inside_market_data_lifecycle(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def operation(name: str) -> AsyncMock:
        async def record() -> None:
            events.append(name)

        return AsyncMock(side_effect=record)

    database = MagicMock(spec=Database)
    database.session_factory = MagicMock()
    database.dispose = operation("database_stopped")
    market_data = MagicMock()
    market_data.start = operation("market_data_started")
    market_data.stop = operation("market_data_stopped")
    scanner = MagicMock()
    scanner.start = operation("scanner_started")
    scanner.stop = operation("scanner_stopped")
    monkeypatch.setattr("app.application.Database", lambda _: database)
    monkeypatch.setattr("app.application.configure_logging", MagicMock())
    monkeypatch.setattr("app.application.create_market_data_service", lambda *_: market_data)
    monkeypatch.setattr("app.application.create_scanner", lambda *_: scanner)
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        assert events == ["market_data_started", "scanner_started"]

    assert events == [
        "market_data_started",
        "scanner_started",
        "scanner_stopped",
        "market_data_stopped",
        "database_stopped",
    ]
