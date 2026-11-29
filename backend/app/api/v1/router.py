"""Compose system routes and future business routers under API version 1."""

from fastapi import APIRouter

from app.api.v1.health import router as health_router
from app.api.v1.market_data import router as market_data_router
from app.api.v1.scanner import router as scanner_router
from app.api.v1.signals import router as signals_router

router = APIRouter(prefix="/api/v1")
router.include_router(health_router, tags=["system"])
router.include_router(market_data_router, tags=["market-data"])
router.include_router(scanner_router, tags=["scanner"])
router.include_router(signals_router, tags=["signals"])
