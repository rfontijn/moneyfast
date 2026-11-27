from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request

from app.application import create_app
from app.core.config import Settings, get_settings
from app.infrastructure.database import Database, get_database


@pytest.mark.asyncio
async def test_startup_initializes_dependencies_and_shutdown_disposes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = MagicMock(spec=Database)
    database.dispose = AsyncMock()
    logging_setup = MagicMock()
    monkeypatch.setattr("app.application.Database", lambda configuration: database)
    monkeypatch.setattr("app.application.configure_logging", logging_setup)
    app = create_app(settings)
    request = Request({"type": "http", "app": app})

    async with app.router.lifespan_context(app):
        assert get_settings(request) is settings
        assert get_database(request) is database
        logging_setup.assert_called_once_with("INFO")

    database.dispose.assert_awaited_once()
    with pytest.raises(RuntimeError, match="not been initialized"):
        get_database(request)
