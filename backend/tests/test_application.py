from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request

from app.application import create_app
from app.core.config import Settings, get_settings
from app.infrastructure.database import Database, get_database
from app.market_data.service import get_market_data_service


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
        logging_setup.assert_called_once_with("INFO")

    database.dispose.assert_awaited_once()
    assert not hasattr(app.state, "market_data")
    with pytest.raises(RuntimeError, match="not been initialized"):
        get_database(request)
