"""Compose system routes and future business routers under API version 1."""

from fastapi import APIRouter

from app.api.v1.health import router as health_router

router = APIRouter(prefix="/api/v1")
router.include_router(health_router, tags=["system"])
