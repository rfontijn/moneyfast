"""Application health endpoint."""

import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_database_session

router = APIRouter()
logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@router.get("/health", response_model=HealthResponse, deprecated=True, include_in_schema=False)
@router.get("/health/live", response_model=HealthResponse)
def get_liveness() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/ready", response_model=HealthResponse, deprecated=True, include_in_schema=False)
@router.get(
    "/health/ready",
    response_model=HealthResponse,
    responses={503: {"description": "Database unavailable"}},
)
async def get_readiness(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_database_session)],
) -> HealthResponse:
    try:
        async with asyncio.timeout(5):
            await session.execute(text("SELECT 1"))
    except (OSError, SQLAlchemyError, TimeoutError) as exc:
        logger.warning(
            "Database readiness check failed",
            extra={
                "event": "database_unavailable",
                "error_type": type(exc).__name__,
                "request_id": getattr(request.state, "request_id", None),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None
    return HealthResponse(status="ok")
