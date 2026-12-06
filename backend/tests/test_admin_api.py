"""Offline tests for the authenticated runtime administration API."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import cast

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError

from app.application import create_app
from app.core.config import Settings
from app.infrastructure.persistence.runtime_repository import (
    PersistedRuntimeSetting,
    RuntimeRepository,
    RuntimeVersionConflict,
)
from app.runtime_control.controller import RuntimeController, RuntimeOperation
from app.runtime_control.models import COMPONENTS

TOKEN = "runtime-admin-token-" + "x" * 43
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ROOT = "/api/v1/admin"


class StubRepository:
    def __init__(self) -> None:
        self.settings: dict[str, PersistedRuntimeSetting] = {}
        self.unavailable = False

    async def load(self) -> dict[str, PersistedRuntimeSetting]:
        if self.unavailable:
            raise RuntimeError("private database detail")
        return dict(self.settings)

    async def set_enabled(
        self,
        component_id: str,
        enabled: bool,
        expected_version: int,
        actor: str,
        request_id: str,
        default_enabled: bool,
    ) -> tuple[PersistedRuntimeSetting, bool]:
        if self.unavailable:
            raise RuntimeError("private database detail")
        current = self.settings.get(
            component_id, PersistedRuntimeSetting(default_enabled, 0, None, None)
        )
        if current.version != expected_version:
            raise RuntimeVersionConflict(current)
        if current.enabled == enabled:
            return current, False
        updated = PersistedRuntimeSetting(
            enabled, current.version + 1, datetime.now(UTC), actor
        )
        self.settings[component_id] = updated
        return updated, True


def admin_settings(settings: Settings, *, enabled: bool = True) -> Settings:
    return settings.model_copy(
        update={
            "admin_api_enabled": enabled,
            "admin_api_token": SecretStr(TOKEN) if enabled else None,
        }
    )


def admin_controller(repository: StubRepository) -> RuntimeController:
    allowed = {component_id: False for component_id in COMPONENTS}
    allowed["paper_trading"] = True
    operations: dict[str, RuntimeOperation | None] = {
        component_id: None for component_id in COMPONENTS
    }
    return RuntimeController(cast(RuntimeRepository, repository), allowed, operations)


@pytest.fixture
def api_app(settings: Settings) -> FastAPI:
    app = create_app(admin_settings(settings))
    return app


@pytest_asyncio.fixture
async def admin_client(
    api_app: FastAPI,
) -> AsyncIterator[tuple[AsyncClient, StubRepository]]:
    repository = StubRepository()
    controller = admin_controller(repository)
    await controller.initialize()
    api_app.state.runtime_controller = controller
    async with AsyncClient(
        transport=ASGITransport(app=api_app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        yield client, repository


def test_admin_router_is_not_registered_when_disabled(settings: Settings) -> None:
    app = create_app(admin_settings(settings, enabled=False))

    assert not any(path.startswith(ROOT) for path in app.openapi()["paths"])


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["", "Basic wrong", "Bearer wrong"])
async def test_authentication_and_no_store_header(
    api_app: FastAPI, authorization: str
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=api_app), base_url="http://testserver"
    ) as client:
        response = await client.get(
            f"{ROOT}/runtime", headers={"Authorization": authorization}
        )

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in response.text


def test_openapi_documents_admin_bearer_auth(api_app: FastAPI) -> None:
    schema = api_app.openapi()

    assert schema["components"]["securitySchemes"]["AdminBearer"]["scheme"] == "bearer"
    for path, operations in schema["paths"].items():
        if path.startswith(ROOT):
            for operation in operations.values():
                assert {"AdminBearer": []} in operation["security"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("root_path", "path_prefix"),
    [("/edge", "/edge"), ("/edge", ""), ("/ap", "")],
)
async def test_root_path_preserves_no_store_on_success_and_error_responses(
    api_app: FastAPI,
    root_path: str,
    path_prefix: str,
) -> None:
    repository = StubRepository()
    controller = admin_controller(repository)
    await controller.initialize()
    api_app.state.runtime_controller = controller
    prefix = f"{path_prefix}{ROOT}"
    update = {"enabled": False, "expected_version": 0, "actor": "operator"}

    async with AsyncClient(
        transport=ASGITransport(app=api_app, root_path=root_path, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        responses = [
            await client.get(f"{prefix}/runtime"),
            await client.put(f"{prefix}/runtime/components/paper_trading", json=update),
            await client.put(f"{prefix}/runtime/components/paper_trading", json=update),
            await client.put(f"{prefix}/runtime/components/unknown", json=update),
            await client.put(
                f"{prefix}/runtime/components/paper_trading",
                json=update | {"extra": True},
            ),
            await client.get(f"{prefix}/runtime", headers={"Authorization": "Bearer wrong"}),
        ]
        repository.unavailable = True
        responses.append(
            await client.put(
                f"{prefix}/runtime/components/paper_trading",
                json={"enabled": True, "expected_version": 1, "actor": "operator"},
            )
        )

    assert [response.status_code for response in responses] == [
        200,
        200,
        409,
        404,
        422,
        401,
        503,
    ]
    assert all(response.headers["cache-control"] == "no-store" for response in responses)
    assert responses[2].json()["detail"]["code"] == "version_conflict"
    assert responses[-1].json()["detail"]["code"] == "desired_state_unavailable"


@pytest.mark.asyncio
async def test_status_and_update_write_contract(
    admin_client: tuple[AsyncClient, StubRepository],
) -> None:
    client, repository = admin_client
    status = await client.get(f"{ROOT}/runtime")

    assert status.status_code == 200
    assert status.headers["cache-control"] == "no-store"
    assert status.json()["desired_state_available"] is True
    component = next(
        item for item in status.json()["components"] if item["id"] == "paper_trading"
    )
    assert component["desired"] is True
    assert component["version"] == 0

    updated = await client.put(
        f"{ROOT}/runtime/components/paper_trading",
        json={"enabled": False, "expected_version": 0, "actor": "operator@example"},
    )
    assert updated.status_code == 200
    assert updated.headers["cache-control"] == "no-store"
    assert updated.json()["desired"] is False
    assert updated.json()["version"] == 1
    assert repository.settings["paper_trading"].updated_by == "operator@example"


@pytest.mark.asyncio
async def test_strict_body_unknown_component_and_version_conflict(
    admin_client: tuple[AsyncClient, StubRepository],
) -> None:
    client, _ = admin_client
    good = {"enabled": False, "expected_version": 0, "actor": "operator"}

    extra = await client.put(
        f"{ROOT}/runtime/components/paper_trading", json=good | {"extra": True}
    )
    bad_actor = await client.put(
        f"{ROOT}/runtime/components/paper_trading", json=good | {"actor": "bad actor"}
    )
    negative_version = await client.put(
        f"{ROOT}/runtime/components/paper_trading",
        json=good | {"expected_version": -1},
    )
    assert (extra.status_code, bad_actor.status_code, negative_version.status_code) == (
        422,
        422,
        422,
    )
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (extra, bad_actor, negative_version)
    )

    unknown = await client.put(f"{ROOT}/runtime/components/not_a_component", json=good)
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["code"] == "unknown_component"

    first = await client.put(
        f"{ROOT}/runtime/components/paper_trading",
        json={"enabled": False, "expected_version": 0, "actor": "operator"},
    )
    stale = await client.put(
        f"{ROOT}/runtime/components/paper_trading",
        json={"enabled": True, "expected_version": 0, "actor": "operator"},
    )
    assert first.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "version_conflict"
    assert stale.json()["detail"]["current"]["version"] == 1
    current_updated_at = datetime.fromisoformat(stale.json()["detail"]["current"]["updated_at"])
    assert current_updated_at.utcoffset() == UTC.utcoffset(None)
    assert stale.headers["cache-control"] == "no-store"


def test_admin_token_validation_is_secret_and_unique(settings: Settings) -> None:
    base = settings.model_dump()
    with pytest.raises(ValidationError):
        Settings.model_validate(base | {"admin_api_enabled": True})
    for invalid in ("too-short", "z" * 43 + "!"):
        with pytest.raises(ValidationError) as error:
            Settings.model_validate(
                base
                | {
                    "admin_api_enabled": True,
                    "admin_api_token": SecretStr(invalid),
                }
            )
        assert invalid not in str(error.value)

    repeated = "a" * 43
    for field in (
        "paper_trading_operator_token",
        "realtime_events_token",
        "paper_bitvavo_api_key",
        "paper_bitvavo_api_secret",
    ):
        with pytest.raises(ValidationError) as error:
            Settings.model_validate(
                base
                | {
                    "admin_api_enabled": True,
                    "admin_api_token": SecretStr(repeated),
                    field: SecretStr(repeated),
                }
            )
        assert repeated not in str(error.value)


@pytest.mark.asyncio
async def test_environment_disallowed_component_returns_fixed_code(
    admin_client: tuple[AsyncClient, StubRepository],
) -> None:
    client, _ = admin_client
    response = await client.put(
        f"{ROOT}/runtime/components/market_data_stream",
        json={"enabled": True, "expected_version": 0, "actor": "operator"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "component_not_allowed"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_unavailable_desired_state_is_reported_by_get_and_rejects_put(
    admin_client: tuple[AsyncClient, StubRepository],
    api_app: FastAPI,
) -> None:
    client, repository = admin_client
    controller = api_app.state.runtime_controller
    controller.desired_state_available = False
    repository.unavailable = True

    status = await client.get(f"{ROOT}/runtime")
    update = await client.put(
        f"{ROOT}/runtime/components/paper_trading",
        json={"enabled": False, "expected_version": 0, "actor": "operator"},
    )

    assert status.status_code == 200
    assert status.json()["desired_state_available"] is False
    assert update.status_code == 503
    assert update.json()["detail"]["code"] == "desired_state_unavailable"
