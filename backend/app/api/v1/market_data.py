"""Read-only market-data ingestion health."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.market_data.candles.status import CandleAggregationStatus
from app.market_data.service import MarketDataService, get_market_data_service
from app.market_data.status import ProviderStatus

router = APIRouter(prefix="/market-data")


class MarketDataStatusResponse(BaseModel):
    providers: tuple[ProviderStatus, ...]
    candles: CandleAggregationStatus | None = None


@router.get("/status", response_model=MarketDataStatusResponse)
async def market_data_status(
    service: Annotated[MarketDataService, Depends(get_market_data_service)],
) -> MarketDataStatusResponse:
    """Provider connection health and, when enabled, candle aggregation coverage."""
    return MarketDataStatusResponse(providers=service.statuses(), candles=service.candle_status())
