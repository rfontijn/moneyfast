"""Read-only market-data ingestion health."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.market_data.service import MarketDataService, get_market_data_service
from app.market_data.status import ProviderStatus

router = APIRouter(prefix="/market-data")


class MarketDataStatusResponse(BaseModel):
    providers: tuple[ProviderStatus, ...]


@router.get("/status", response_model=MarketDataStatusResponse)
async def market_data_status(
    service: Annotated[MarketDataService, Depends(get_market_data_service)],
) -> MarketDataStatusResponse:
    """Connection state, subscriptions and per-channel data freshness of each provider."""
    return MarketDataStatusResponse(providers=service.statuses())
