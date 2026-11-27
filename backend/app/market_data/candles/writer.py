"""Batched, first-write-wins persistence of finalized candles."""

import logging
from collections import deque
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import OHLCVCandle
from app.infrastructure.persistence.market_records import exact_numeric
from app.infrastructure.persistence.market_repository import CandleInsertResult, CandleRepository
from app.market_data.candles.status import PersistenceStatus

logger = logging.getLogger(__name__)

_RETRY_INITIAL = timedelta(seconds=1)
_RETRY_MAX = timedelta(seconds=60)
DEFAULT_MAX_PENDING = 100_000
# Errors caused by the data itself; retrying the same candle cannot succeed.
_PERMANENT_ERRORS = (IntegrityError, DataError)


class CandleStore(Protocol):
    """Stores finalized candles atomically; existing candles are left unchanged."""

    async def __call__(self, candles: Sequence[OHLCVCandle], /) -> CandleInsertResult: ...


class SqlCandleStore:
    """One transaction per call, using the existing first-write-wins repository."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def __call__(self, candles: Sequence[OHLCVCandle], /) -> CandleInsertResult:
        async with self._session_factory() as session, session.begin():
            return await CandleRepository(session).add_finalized(candles)


class CandleWriter:
    """Writes finalized candles in batches; each batch is one transaction.

    Candles stay pending until written. Transient database errors keep them
    and schedule a retry with backoff; a batch rejected for data reasons is
    retried candle by candle so one bad candle cannot block the others.
    Duplicate candles are left unchanged by the database (first write wins).
    """

    def __init__(
        self,
        store: CandleStore,
        *,
        batch_size: int,
        flush_interval: timedelta,
        max_pending: int = DEFAULT_MAX_PENDING,
    ) -> None:
        if batch_size < 1 or max_pending < batch_size:
            raise ValueError("invalid batch_size or max_pending")
        if flush_interval <= timedelta(0):
            raise ValueError("flush_interval must be positive")
        self._store = store
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._max_pending = max_pending
        self._pending: deque[tuple[OHLCVCandle, datetime]] = deque()
        self._retry_at: datetime | None = None
        self._failures_in_row = 0
        self.persisted = 0
        self.duplicates = 0
        self.rejected = 0
        self.dropped = 0
        self.failed_attempts = 0
        self.last_error: str | None = None
        self.last_flush_at: datetime | None = None

    @property
    def pending(self) -> int:
        return len(self._pending)

    def enqueue(self, candle: OHLCVCandle, now: datetime) -> bool:
        try:
            if not candle.is_final:
                raise ValueError("candle is not finalized")
            for name in ("open", "high", "low", "close", "volume"):
                exact_numeric(getattr(candle, name), name)
        except ValueError as exc:
            self.rejected += 1
            logger.error(
                "Finalized candle cannot be stored without rounding; not persisted",
                extra={
                    **_candle_log(candle),
                    "event": "candles.persist_rejected",
                    "reason": str(exc),
                },
            )
            return False
        if len(self._pending) >= self._max_pending:
            lost, _ = self._pending.popleft()
            self.dropped += 1
            logger.error(
                "Candle persistence backlog is full; dropping the oldest pending candle",
                extra={
                    **_candle_log(lost),
                    "event": "candles.persist_dropped",
                    "count": self.dropped,
                },
            )
        self._pending.append((candle, now))
        return True

    def next_flush_at(self) -> datetime | None:
        if not self._pending:
            return None
        if self._retry_at is not None:
            return self._retry_at
        if len(self._pending) >= self._batch_size:
            return self._pending[0][1]
        return self._pending[0][1] + self._flush_interval

    def is_due(self, now: datetime) -> bool:
        due = self.next_flush_at()
        return due is not None and due <= now

    async def flush(self, now: datetime, *, force: bool = False) -> None:
        """Write pending candles; ``force`` ignores the batch, interval and retry schedule."""
        if not force and not self.is_due(now):
            return
        while self._pending:
            if not force and len(self._pending) < self._batch_size and not self._interval_due(now):
                break
            chunk = [candle for candle, _ in list(self._pending)[: self._batch_size]]
            try:
                await self._write(chunk)
            except _PERMANENT_ERRORS:
                if not await self._write_individually(chunk, now):
                    return
            except Exception as exc:
                self._transient_failure(exc, now)
                return
            else:
                self._done(len(chunk))
            self._failures_in_row = 0
            self._retry_at = None
            self.last_flush_at = now

    def status(self) -> PersistenceStatus:
        return PersistenceStatus(
            pending=self.pending,
            persisted=self.persisted,
            duplicates=self.duplicates,
            rejected=self.rejected,
            dropped=self.dropped,
            failed_attempts=self.failed_attempts,
            last_error=self.last_error,
            last_flush_at=self.last_flush_at,
        )

    def _interval_due(self, now: datetime) -> bool:
        return bool(self._pending) and self._pending[0][1] + self._flush_interval <= now

    async def _write(self, candles: Sequence[OHLCVCandle]) -> None:
        result = await self._store(candles)
        self.persisted += result.inserted
        self.duplicates += result.duplicates

    async def _write_individually(self, candles: Sequence[OHLCVCandle], now: datetime) -> bool:
        for candle in candles:
            try:
                await self._write([candle])
            except _PERMANENT_ERRORS as exc:
                self.rejected += 1
                self.last_error = type(exc).__name__
                logger.error(
                    "Database rejected a finalized candle; not persisted",
                    extra={
                        **_candle_log(candle),
                        "event": "candles.persist_rejected",
                        "error_type": type(exc).__name__,
                    },
                )
            except Exception as exc:
                self._transient_failure(exc, now)
                return False
            self._done(1)
        return True

    def _done(self, count: int) -> None:
        for _ in range(count):
            self._pending.popleft()

    def _transient_failure(self, exc: Exception, now: datetime) -> None:
        self.failed_attempts += 1
        self._failures_in_row += 1
        self.last_error = type(exc).__name__
        delay = min(_RETRY_INITIAL * 2 ** (self._failures_in_row - 1), _RETRY_MAX)
        self._retry_at = now + delay
        logger.error(
            "Failed to persist finalized candles; will retry",
            extra={
                "event": "candles.persist_failed",
                "error_type": type(exc).__name__,
                "count": len(self._pending),
                "delay_seconds": delay.total_seconds(),
            },
        )


def _candle_log(candle: OHLCVCandle) -> dict[str, object]:
    return {
        "provider": candle.source,
        "instrument_id": str(candle.instrument_id),
        "timeframe": candle.timeframe.value,
        "open_time": candle.open_time.isoformat(),
    }
