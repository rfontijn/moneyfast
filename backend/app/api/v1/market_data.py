"""Read-only market-data ingestion health and historical candles."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import DataSourceId, InstrumentId, OHLCVCandle, TimeFrame
from app.infrastructure.database import get_database_session
from app.market_data.candles.history import (
    DEFAULT_CANDLE_LIMIT,
    MAX_CANDLE_LIMIT,
    AmbiguousCandleSourceError,
    CandleQuery,
    CandleQueryError,
    UnknownInstrumentError,
    query_candles,
)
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


# Keep in sync with app.core.config.SUPPORTED_CANDLE_TIMEFRAMES (enforced by a test).
CandleTimeframe = Literal["1m", "5m"]


class CandleResponse(BaseModel):
    open_time: datetime = Field(description="Interval start (UTC, inclusive).")
    close_time: datetime = Field(description="Interval end (UTC, exclusive).")
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Field(description="Base-asset volume traded in the interval.")
    source: str

    @classmethod
    def from_candle(cls, candle: OHLCVCandle) -> "CandleResponse":
        return cls(
            open_time=candle.open_time,
            close_time=candle.close_time,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            source=candle.source,
        )


class CandleHistoryResponse(BaseModel):
    instrument_id: UUID
    timeframe: CandleTimeframe
    from_: datetime = Field(alias="from", description="Requested start (UTC, inclusive).")
    to: datetime = Field(description="Requested end (UTC, exclusive).")
    source: str | None = Field(
        description="Source of the returned candles; null when the range has no candles."
    )
    count: int = Field(description="Number of candles in this response.")
    has_more: bool = Field(description="More candles exist in the range beyond `limit`.")
    next_from: datetime | None = Field(
        description="Open time of the next candle; pass it as `from` to fetch the next page."
    )
    candles: list[CandleResponse]

    model_config = ConfigDict(populate_by_name=True)


@router.get(
    "/candles",
    response_model=CandleHistoryResponse,
    response_model_by_alias=True,
    summary="Historical OHLCV candles",
    responses={
        404: {"description": "The instrument does not exist."},
        409: {"description": "Several sources have candles in the range and no source was given."},
        422: {
            "description": "Invalid parameters: unsupported timeframe, missing or naive"
            " timestamp, `from` not before `to`, range too large or limit out of bounds."
        },
    },
)
async def list_candles(
    session: Annotated[AsyncSession, Depends(get_database_session)],
    instrument_id: Annotated[UUID, Query(description="Internal instrument identifier.")],
    timeframe: Annotated[CandleTimeframe, Query(description="Candle interval.")],
    from_: Annotated[
        AwareDatetime,
        Query(alias="from", description="Inclusive start; ISO 8601 with a timezone offset."),
    ],
    to: Annotated[
        AwareDatetime,
        Query(description="Exclusive end; ISO 8601 with a timezone offset."),
    ],
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_CANDLE_LIMIT, description="Maximum number of candles to return."),
    ] = DEFAULT_CANDLE_LIMIT,
    source: Annotated[
        DataSourceId | None,
        Query(description="Restrict to one data source, e.g. `bitvavo`."),
    ] = None,
) -> CandleHistoryResponse:
    """Return persisted, finalized candles with `from <= open_time < to`, oldest first.

    Timestamps are normalized to UTC. Only finalized candles are stored, so open or
    incomplete intervals are never returned, and gaps are not filled with synthetic
    candles. A query may span at most 10,080 intervals (7 days of 1m, 35 days of 5m).
    Without `source` the range must contain candles from at most one source.
    Prices and volumes are exact decimals serialized as strings.
    """
    try:
        query = CandleQuery(
            instrument_id=InstrumentId(instrument_id),
            timeframe=TimeFrame(timeframe),
            start=from_,
            end=to,
            limit=limit,
            source=source,
        )
    except CandleQueryError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    try:
        page = await query_candles(session, query)
    except UnknownInstrumentError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except AmbiguousCandleSourceError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "sources": list(exc.sources)},
        ) from None
    return CandleHistoryResponse(
        instrument_id=query.instrument_id,
        timeframe=timeframe,
        from_=query.start,
        to=query.end,
        source=page.source,
        count=len(page.candles),
        has_more=page.has_more,
        next_from=page.next_from,
        candles=[CandleResponse.from_candle(candle) for candle in page.candles],
    )
