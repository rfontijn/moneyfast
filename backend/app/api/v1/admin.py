"""Authenticated server-to-server runtime administration."""

import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.infrastructure.persistence.runtime_repository import RuntimeVersionConflict
from app.runtime_control.controller import (
    RuntimeApplyError,
    RuntimeController,
    RuntimeDesiredStateUnavailable,
)
from app.runtime_control.models import RuntimeActualState, RuntimeComponentView

bearer = HTTPBearer(auto_error=False, scheme_name="AdminBearer")
router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin"],
    responses={
        401: {"description": "Missing or invalid administrator bearer token."},
        404: {"description": "Unknown runtime component."},
        409: {"description": "Runtime precondition or version conflict."},
        503: {"description": "Runtime desired state is unavailable."},
    },
)


class RuntimeComponentResponse(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    id: str
    allowed: bool
    desired: bool
    actual: RuntimeActualState
    requires: tuple[str, ...]
    required_by: tuple[str, ...]
    version: int
    updated_at: AwareDatetime | None
    updated_by: str | None
    error_code: str | None

    @classmethod
    def of(cls, view: RuntimeComponentView) -> "RuntimeComponentResponse":
        return cls(
            id=view.component_id,
            allowed=view.allowed,
            desired=view.desired,
            actual=view.actual,
            requires=view.requires,
            required_by=view.required_by,
            version=view.version,
            updated_at=view.updated_at,
            updated_by=view.updated_by,
            error_code=view.error_code,
        )


class RuntimeStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    desired_state_available: bool
    components: tuple[RuntimeComponentResponse, ...]


class RuntimeComponentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    expected_version: int = Field(ge=0)
    actor: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_.@-]+$",
    )


async def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> None:
    expected = get_settings(request).admin_api_token
    if (
        credentials is None
        or expected is None
        or not secrets.compare_digest(
            credentials.credentials.encode("utf-8"), expected.get_secret_value().encode("utf-8")
        )
    ):
        raise HTTPException(
            401, "Administrator authentication required", headers={"WWW-Authenticate": "Bearer"}
        )


def is_admin_path(request: Request) -> bool:
    path: str = request.scope.get("path", request.url.path)
    root_path: str = request.scope.get("root_path", "")
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        path = path[len(root_path) :] or "/"
    return path == "/api/v1/admin" or path.startswith("/api/v1/admin/")


def get_controller(request: Request) -> RuntimeController:
    controller = getattr(request.app.state, "runtime_controller", None)
    if not isinstance(controller, RuntimeController):
        raise HTTPException(503, detail={"code": "desired_state_unavailable"})
    return controller


@router.get(
    "/runtime",
    response_model=RuntimeStatusResponse,
    dependencies=[Depends(require_admin)],
    responses={503: {"description": "Desired state could not be read from PostgreSQL."}},
)
async def get_runtime_status(
    controller: RuntimeController = Depends(get_controller),
) -> RuntimeStatusResponse:
    return RuntimeStatusResponse(
        desired_state_available=controller.desired_state_available,
        components=tuple(RuntimeComponentResponse.of(item) for item in controller.components()),
    )


@router.put(
    "/runtime/components/{component_id}",
    response_model=RuntimeComponentResponse,
    dependencies=[Depends(require_admin)],
    responses={
        409: {
            "description": "Version conflict, disabled prerequisite, enabled dependent, "
            "or environment disallowance."
        },
        503: {"description": "Desired state could not be written to PostgreSQL."},
    },
)
async def set_runtime_component(
    component_id: str,
    body: RuntimeComponentUpdateRequest,
    request: Request,
    controller: RuntimeController = Depends(get_controller),
) -> RuntimeComponentResponse:
    try:
        result = await controller.set_enabled(
            component_id,
            body.enabled,
            body.expected_version,
            body.actor,
            getattr(request.state, "request_id", ""),
        )
    except KeyError:
        raise HTTPException(404, detail={"code": "unknown_component"}) from None
    except RuntimeVersionConflict:
        raise HTTPException(
            409,
            detail={
                "code": "version_conflict",
                "current": RuntimeComponentResponse.of(
                    controller.component(component_id)
                ).model_dump(mode="json"),
            },
        ) from None
    except RuntimeApplyError as exc:
        detail: dict[str, object] = {"code": exc.code}
        if exc.components:
            detail["components"] = list(exc.components)
        raise HTTPException(409, detail=detail) from None
    except RuntimeDesiredStateUnavailable:
        raise HTTPException(503, detail={"code": "desired_state_unavailable"}) from None
    return RuntimeComponentResponse.of(result.component)
