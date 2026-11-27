from typing import Annotated
from unittest.mock import MagicMock

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_database, get_database_session


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_session_dependency_closes_on_success_and_failure(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    database = get_database(Request({"type": "http", "app": app}))
    monkeypatch.setattr(database, "session_factory", MagicMock(return_value=session))

    @app.get("/test-session")
    async def session_route(
        dependency: Annotated[AsyncSession, Depends(get_database_session)],
    ) -> dict[str, str]:
        await dependency.execute(text("SELECT 1"))
        if fail:
            raise RuntimeError("test-session-failed")
        return {"status": "ok"}

    if fail:
        with pytest.raises(RuntimeError, match="test-session-failed"):
            await client.get("/test-session")
    else:
        assert (await client.get("/test-session")).status_code == 200

    session.__aexit__.assert_awaited_once()
    session.commit.assert_not_awaited()
    session.execute.assert_awaited_once()
