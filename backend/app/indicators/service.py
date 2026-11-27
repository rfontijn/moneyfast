"""Read-only indicator service over persisted candles.

Candles are fetched only through ``query_candles``; nothing is written, cached or exposed
over HTTP. Before the requested range a bounded warm-up of ``settings.warmup_intervals``
intervals is fetched. That bounded history is a deliberate MVP trade-off: recursive
indicators (EMA, MACD, RSI, ATR) for the same candle can differ slightly between requests
with different start positions, between ``next_from`` pages, and between backtesting and
live calculations whose histories differ. ``IndicatorSeries.metadata`` records which
history was used so results stay traceable.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.engine import compute_snapshots
from app.indicators.models import CandleGap, IndicatorSnapshot
from app.indicators.settings import DEFAULT_INDICATOR_SETTINGS, IndicatorSettings
from app.market_data.candles.history import (
    DEFAULT_CANDLE_LIMIT,
    MAX_CANDLE_LIMIT,
    CandlePage,
    CandleQuery,
    query_candles,
)


class CandlePageFetcher(Protocol):
    async def __call__(self, session: AsyncSession, query: CandleQuery) -> CandlePage: ...


@dataclass(frozen=True, slots=True)
class IndicatorQuery:
    """Snapshots for candles with ``start <= open_time < end``; validated like ``CandleQuery``."""

    instrument_id: InstrumentId
    timeframe: TimeFrame
    start: datetime
    end: datetime
    limit: int = DEFAULT_CANDLE_LIMIT
    source: str | None = None

    def __post_init__(self) -> None:
        candle_query = self.to_candle_query()
        object.__setattr__(self, "start", candle_query.start)
        object.__setattr__(self, "end", candle_query.end)

    def to_candle_query(self) -> CandleQuery:
        return CandleQuery(
            instrument_id=self.instrument_id,
            timeframe=self.timeframe,
            start=self.start,
            end=self.end,
            limit=self.limit,
            source=self.source,
        )


@dataclass(frozen=True, slots=True)
class CalculationMetadata:
    """History actually used for the calculation."""

    warmup_intervals: int
    # ``query.start - warmup_intervals * timeframe``: the earliest open time fetched.
    requested_warmup_start: datetime
    # Open time of the first candle fed to the engine; None when nothing was returned.
    calculation_start: datetime | None
    # Candles before ``query.start`` fed to the engine.
    warmup_candle_count: int
    settings: IndicatorSettings


@dataclass(frozen=True, slots=True)
class IndicatorSeries:
    query: IndicatorQuery
    source: str | None
    metadata: CalculationMetadata
    snapshots: tuple[IndicatorSnapshot, ...]
    # Gaps within the warm-up window and the returned range.
    gaps: tuple[CandleGap, ...]
    # Open time of the first candle beyond this page, as returned by ``query_candles``.
    next_from: datetime | None


async def compute_indicators(
    session: AsyncSession,
    query: IndicatorQuery,
    *,
    settings: IndicatorSettings = DEFAULT_INDICATOR_SETTINGS,
    fetch_page: CandlePageFetcher = query_candles,
) -> IndicatorSeries:
    """Compute indicator snapshots for one page of persisted candles.

    Raises the ``query_candles`` errors unchanged (unknown instrument, ambiguous source).
    """
    if settings.warmup_intervals > MAX_CANDLE_LIMIT:
        raise ValueError(f"warmup_intervals may be at most {MAX_CANDLE_LIMIT}")
    candle_query = query.to_candle_query()
    requested_warmup_start = candle_query.start - candle_query.timeframe.duration * (
        settings.warmup_intervals
    )
    page = await fetch_page(session, candle_query)
    if not page.candles:
        return IndicatorSeries(
            query=query,
            source=page.source,
            metadata=CalculationMetadata(
                warmup_intervals=settings.warmup_intervals,
                requested_warmup_start=requested_warmup_start,
                calculation_start=None,
                warmup_candle_count=0,
                settings=settings,
            ),
            snapshots=(),
            gaps=(),
            next_from=page.next_from,
        )
    warmup: tuple[OHLCVCandle, ...] = ()
    if settings.warmup_intervals:
        warmup_page = await fetch_page(
            session,
            CandleQuery(
                instrument_id=candle_query.instrument_id,
                timeframe=candle_query.timeframe,
                start=requested_warmup_start,
                end=candle_query.start,
                limit=settings.warmup_intervals,
                source=page.source,
            ),
        )
        warmup = warmup_page.candles
    result = compute_snapshots((*warmup, *page.candles), settings)
    return IndicatorSeries(
        query=query,
        source=page.source,
        metadata=CalculationMetadata(
            warmup_intervals=settings.warmup_intervals,
            requested_warmup_start=requested_warmup_start,
            calculation_start=(warmup or page.candles)[0].open_time,
            warmup_candle_count=len(warmup),
            settings=settings,
        ),
        snapshots=tuple(
            snapshot for snapshot in result.snapshots if snapshot.open_time >= candle_query.start
        ),
        gaps=result.gaps,
        next_from=page.next_from,
    )
