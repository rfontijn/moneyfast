"""Read-only queries over persisted signals."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.persistence import InstrumentRepository, SignalRepository
from app.market_data.candles.history import CandleQuery, UnknownInstrumentError
from app.signals.models import Signal

DEFAULT_SIGNAL_LIMIT = 500
MAX_SIGNAL_LIMIT = 500


class SignalPageTooSmallError(ValueError):
    """More signals share one signal time than fit in one page."""


@dataclass(frozen=True, slots=True)
class SignalPage:
    signals: tuple[Signal, ...]
    # Signal time of the first signal beyond this page; use it as the next ``from``.
    next_from: datetime | None

    @property
    def has_more(self) -> bool:
        return self.next_from is not None


def paginate(rows: Sequence[Signal], limit: int) -> SignalPage:
    """Build a page from up to ``limit + 1`` ordered rows.

    A page never ends inside a group of signals with the same signal time, because the
    next page starts at ``next_from`` inclusive and would repeat them.
    """
    if len(rows) <= limit:
        return SignalPage(signals=tuple(rows), next_from=None)
    boundary = rows[limit].signal_time
    page = tuple(signal for signal in rows[:limit] if signal.signal_time < boundary)
    if not page:
        raise SignalPageTooSmallError(
            f"More than {limit} signals share signal_time {boundary.isoformat()}; increase limit"
        )
    return SignalPage(signals=page, next_from=boundary)


async def query_signals(
    session: AsyncSession, query: CandleQuery, strategy_id: str | None = None
) -> SignalPage:
    """Return stored signals with ``query.start <= signal_time < query.end``.

    ``query`` carries the validated instrument, timeframe, range, limit and source.
    """
    async with session.begin():
        await session.execute(text("SET TRANSACTION READ ONLY"))
        if await InstrumentRepository(session).get(query.instrument_id) is None:
            raise UnknownInstrumentError(query.instrument_id)
        rows = await SignalRepository(session).list_page(
            query.instrument_id,
            query.timeframe,
            query.start,
            query.end,
            limit=query.limit + 1,
            source=query.source,
            strategy_id=strategy_id,
        )
    return paginate(rows, query.limit)
