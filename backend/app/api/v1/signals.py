"""Read-only latest signals and stored signal history."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.market_data import CandleTimeframe
from app.api.v1.scanner import latest_scanner_results
from app.domain.market import DataSourceId, InstrumentId, TimeFrame
from app.infrastructure.database import get_database_session
from app.market_data.candles.history import CandleQuery, CandleQueryError, UnknownInstrumentError
from app.scanner.runtime import ScannerRuntime, get_scanner
from app.signals import Signal, SignalEngine
from app.signals.history import (
    DEFAULT_SIGNAL_LIMIT,
    MAX_SIGNAL_LIMIT,
    SignalPageTooSmallError,
    query_signals,
)
from app.signals.latest import LatestSignals, build_latest_signals
from app.strategies import EmaTrendRsiStrategy
from app.strategies.models import StrategyId

router = APIRouter(prefix="/signals")

_STRATEGY = EmaTrendRsiStrategy()
_ENGINE = SignalEngine()


def current_latest_signals(scanner: ScannerRuntime) -> LatestSignals:
    """Latest signals of the current scanner targets, or ``503`` with the scanner's code."""
    return build_latest_signals(latest_scanner_results(scanner), _STRATEGY, _ENGINE)


@router.get(
    "/latest",
    response_model=LatestSignals,
    summary="Latest signals for current scanner targets",
    responses={
        503: {
            "description": "Scanner is disabled, has not finished a run, or its last run failed"
            " before a result could be recorded."
        }
    },
)
async def latest_signals(
    scanner: Annotated[ScannerRuntime, Depends(get_scanner)],
) -> Response:
    latest = current_latest_signals(scanner)
    # Serialized directly: re-validating the response against the declared base
    # StrategyConfig would reject the strategy-specific configuration fields.
    return Response(content=latest.model_dump_json(), media_type="application/json")


class SignalHistory(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)

    from_: datetime = Field(alias="from", description="Requested start (UTC, inclusive).")
    to: datetime = Field(description="Requested end (UTC, exclusive).")
    limit: int
    items: tuple[Signal, ...]
    has_more: bool = Field(description="More signals exist in the range beyond this page.")
    next_from: datetime | None = Field(
        description="Signal time of the next signal; pass it as `from` to fetch the next page."
    )


@router.get(
    "/history",
    response_model=SignalHistory,
    response_model_by_alias=True,
    summary="Stored signal history",
    responses={
        404: {"description": "The instrument does not exist."},
        422: {
            "description": "Invalid parameters: unsupported timeframe, missing or naive"
            " timestamp, `from` not before `to`, range too large, limit out of bounds, or"
            " more signals with one signal time than `limit`."
        },
    },
)
async def signal_history(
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
        Query(ge=1, le=MAX_SIGNAL_LIMIT, description="Maximum number of signals to return."),
    ] = DEFAULT_SIGNAL_LIMIT,
    source: Annotated[
        DataSourceId | None,
        Query(description="Restrict to one data source, e.g. `bitvavo`."),
    ] = None,
    strategy_id: Annotated[
        StrategyId | None,
        Query(description="Restrict to one strategy, e.g. `ema_trend_rsi`."),
    ] = None,
) -> Response:
    """Return stored signals with `from <= signal_time < to`, oldest first.

    Signals are ordered by signal time, source, strategy and version. Range, timeframe,
    source and limit rules match the candle endpoint. Only stored `signal` results are
    returned; they are not risk-validated. Decimals are serialized as strings.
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
        page = await query_signals(session, query, strategy_id)
    except UnknownInstrumentError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except SignalPageTooSmallError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    history = SignalHistory(
        from_=query.start,
        to=query.end,
        limit=query.limit,
        items=page.signals,
        has_more=page.has_more,
        next_from=page.next_from,
    )
    # Serialized directly for the same reason as the latest signals.
    return Response(content=history.model_dump_json(by_alias=True), media_type="application/json")
