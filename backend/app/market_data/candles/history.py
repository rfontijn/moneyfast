"""Read-only, provider-independent queries over persisted (finalized) candles."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import SUPPORTED_CANDLE_TIMEFRAMES
from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.infrastructure.persistence import CandleRepository, InstrumentRepository

DEFAULT_CANDLE_LIMIT = 500
MAX_CANDLE_LIMIT = 1000
# A single query may span at most this many intervals: 7 days of 1m, 35 days of 5m.
MAX_QUERY_INTERVALS = 10_080


class CandleQueryError(ValueError):
    """The query parameters are invalid or exceed the allowed bounds."""


class UnknownInstrumentError(LookupError):
    def __init__(self, instrument_id: InstrumentId) -> None:
        super().__init__(f"Instrument {instrument_id} does not exist")
        self.instrument_id = instrument_id


class AmbiguousCandleSourceError(LookupError):
    """Candles from several sources exist in the range and no source was given."""

    def __init__(self, sources: tuple[str, ...]) -> None:
        super().__init__("Candles from multiple sources exist in the range; specify a source")
        self.sources = sources


@dataclass(frozen=True, slots=True)
class CandleQuery:
    """Candles with ``start <= open_time < end``; timestamps are normalized to UTC."""

    instrument_id: InstrumentId
    timeframe: TimeFrame
    start: datetime
    end: datetime
    limit: int = DEFAULT_CANDLE_LIMIT
    source: str | None = None

    def __post_init__(self) -> None:
        if self.timeframe not in SUPPORTED_CANDLE_TIMEFRAMES:
            raise CandleQueryError(f"Timeframe {self.timeframe.value} is not supported")
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise CandleQueryError("from and to must include a timezone offset")
        object.__setattr__(self, "start", self.start.astimezone(UTC))
        object.__setattr__(self, "end", self.end.astimezone(UTC))
        if self.start >= self.end:
            raise CandleQueryError("from must be earlier than to")
        if self.end - self.start > self.timeframe.duration * MAX_QUERY_INTERVALS:
            raise CandleQueryError(
                f"The time range may span at most {MAX_QUERY_INTERVALS} {self.timeframe.value}"
                " intervals"
            )
        if not 1 <= self.limit <= MAX_CANDLE_LIMIT:
            raise CandleQueryError(f"limit must be between 1 and {MAX_CANDLE_LIMIT}")


@dataclass(frozen=True, slots=True)
class CandlePage:
    query: CandleQuery
    source: str | None
    candles: tuple[OHLCVCandle, ...]
    # Open time of the first candle beyond this page; use it as the next ``from``.
    next_from: datetime | None

    @property
    def has_more(self) -> bool:
        return self.next_from is not None


async def query_candles(session: AsyncSession, query: CandleQuery) -> CandlePage:
    """Return the first ``query.limit`` persisted candles in ascending open time.

    Only finalized candles are persisted, so none are open or incomplete. Missing
    intervals stay missing: no synthetic or zero-volume candles are produced.
    """
    if await InstrumentRepository(session).get(query.instrument_id) is None:
        raise UnknownInstrumentError(query.instrument_id)
    candles = CandleRepository(session)
    source = query.source
    if source is None:
        sources = await candles.list_sources(
            query.instrument_id, query.timeframe, query.start, query.end, limit=2
        )
        if len(sources) > 1:
            raise AmbiguousCandleSourceError(tuple(sources))
        if not sources:
            return CandlePage(query=query, source=None, candles=(), next_from=None)
        source = sources[0]
    rows = await candles.list_page(
        query.instrument_id,
        query.timeframe,
        query.start,
        query.end,
        limit=query.limit + 1,
        source=source,
    )
    next_from = rows[query.limit].open_time if len(rows) > query.limit else None
    return CandlePage(
        query=query, source=source, candles=tuple(rows[: query.limit]), next_from=next_from
    )
