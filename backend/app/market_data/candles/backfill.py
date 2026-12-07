"""Provider-independent historical candle backfill orchestration.

Bitvavo documentation consulted by the user on 2026-12-07:
https://docs.bitvavo.com/docs/websocket-api/get-candlestick-data/
https://docs.bitvavo.com/docs/rest-api/
The user reported that direct requests to docs.bitvavo.com returned HTTP 403. The REST
reference lists the supported interval codes; the WebSocket use of the same codes is not
independently confirmed. Start/end inclusivity and inclusion of the open candle are unknown.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame

logger = logging.getLogger(__name__)

HISTORICAL_SOURCE = "bitvavo_history"
MAX_WINDOW_INTERVALS = 1000
MAX_PROVIDER_RESPONSE_CANDLES = 1440
MAX_RATE_LIMIT_ATTEMPTS = 3
_PROVIDER_ERROR_CODES = frozenset(
    {
        "rate_limited",
        "timeout",
        "connection_failed",
        "interval_rejected",
        "invalid_response",
        "unexpected_page_size",
        "no_progress",
    }
)


class BackfillStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class HistoricalCandle:
    """Normalized, but not yet trusted, candle fields returned by a provider."""

    open_time: datetime | None
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal | None


@dataclass(frozen=True, slots=True)
class HistoricalCandlePage:
    candles: tuple[HistoricalCandle, ...]


class HistoricalCandleProvider(Protocol):
    async def fetch_window(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
        /,
    ) -> HistoricalCandlePage: ...


class BackfillProviderError(Exception):
    def __init__(self, code: str) -> None:
        if code not in _PROVIDER_ERROR_CODES:
            raise ValueError("unsupported backfill provider error code")
        super().__init__(code)
        self.code = code


class BackfillStoreUnavailable(Exception):
    """The job or candle store could not complete a database operation."""


class BackfillJobConflict(Exception):
    """A client-selected job ID already belongs to a different request."""


class BackfillAlreadyRunning(Exception):
    """Another backfill is already active in this process."""


@dataclass(frozen=True, slots=True)
class BackfillRequest:
    job_id: UUID
    market: str
    instrument_id: InstrumentId
    timeframe: TimeFrame
    range_start: datetime
    range_end: datetime
    requested_by: str


@dataclass(frozen=True, slots=True)
class BackfillJob:
    id: UUID
    market: str
    instrument_id: InstrumentId
    timeframe: TimeFrame
    source: str
    range_start: datetime
    range_end: datetime
    status: BackfillStatus
    cursor: datetime
    fetched_count: int
    inserted_count: int
    duplicate_count: int
    rejected_count: int
    out_of_window_count: int
    error_code: str | None
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @property
    def expected_intervals(self) -> int:
        return (self.range_end - self.range_start) // self.timeframe.duration

    @property
    def processed_intervals(self) -> int:
        cursor = min(max(self.cursor, self.range_start), self.range_end)
        return (cursor - self.range_start) // self.timeframe.duration


class BackfillStore(Protocol):
    async def create(self, request: BackfillRequest, created_at: datetime) -> BackfillJob: ...

    async def get(self, job_id: UUID) -> BackfillJob | None: ...

    async def list_recent(self, limit: int) -> tuple[BackfillJob, ...]: ...

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BackfillJob: ...

    async def save_window(
        self,
        job_id: UUID,
        candles: Sequence[OHLCVCandle],
        *,
        cursor: datetime,
        fetched: int,
        rejected: int,
        out_of_window: int,
    ) -> BackfillJob: ...

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BackfillStatus,
        error_code: str | None,
        finished_at: datetime,
    ) -> BackfillJob: ...

    async def interrupt_open_jobs(self, finished_at: datetime) -> None: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _validation_sort_key(candle: HistoricalCandle) -> tuple[bool, datetime]:
    open_time = candle.open_time
    if open_time is None or open_time.utcoffset() is None:
        return True, datetime.max.replace(tzinfo=UTC)
    return False, open_time.astimezone(UTC)


class HistoricalBackfillManager:
    """Owns the single active backfill task for the process."""

    def __init__(
        self,
        store: BackfillStore,
        provider: HistoricalCandleProvider,
        *,
        settlement_seconds: int,
        request_interval_seconds: float,
        rate_limit_cooldown_seconds: float,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._provider = provider
        self._settlement = timedelta(seconds=settlement_seconds)
        self._request_interval = request_interval_seconds
        self._rate_limit_cooldown = rate_limit_cooldown_seconds
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._active_id: UUID | None = None
        self._task: asyncio.Task[None] | None = None
        self._cancel_requested = asyncio.Event()
        self._last_request_at: datetime | None = None

    async def startup(self) -> None:
        await self._store.interrupt_open_jobs(self._now())

    def utc_now(self) -> datetime:
        return self._now()

    async def create(self, request: BackfillRequest) -> tuple[BackfillJob, bool]:
        async with self._lock:
            existing = await self._store.get(request.job_id)
            if existing is not None:
                if not self._matches(existing, request):
                    raise BackfillJobConflict
                return existing, False
            if self._task is not None and not self._task.done():
                raise BackfillAlreadyRunning
            job = await self._store.create(request, self._now())
            self._active_id = job.id
            self._cancel_requested = asyncio.Event()
            self._task = asyncio.create_task(self._run(job), name=f"candle-backfill-{job.id}")
            return job, True

    async def get(self, job_id: UUID) -> BackfillJob | None:
        return await self._store.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BackfillJob, ...]:
        return await self._store.list_recent(limit)

    async def cancel(self, job_id: UUID) -> BackfillJob | None:
        async with self._lock:
            job = await self._store.get(job_id)
            if job is None:
                return None
            if job.status in {BackfillStatus.QUEUED, BackfillStatus.RUNNING}:
                if self._active_id == job_id and self._task is not None and not self._task.done():
                    self._cancel_requested.set()
                else:
                    return await self._store.finish(
                        job_id,
                        status=BackfillStatus.CANCELLED,
                        error_code=None,
                        finished_at=self._now(),
                    )
            return job

    async def shutdown(self) -> None:
        task = self._task
        if task is None or task.done():
            return
        self._cancel_requested.set()
        await task

    async def _run(self, initial: BackfillJob) -> None:
        job_id = initial.id
        try:
            job = await self._store.mark_running(job_id, self._now())
            cursor = job.cursor
            while cursor < job.range_end:
                window_start = cursor
                window_end = min(
                    window_start + job.timeframe.duration * MAX_WINDOW_INTERVALS,
                    job.range_end,
                )
                if window_end <= window_start:
                    raise BackfillProviderError("no_progress")
                window_intervals = (window_end - window_start) // job.timeframe.duration
                page = await self._fetch_with_retry(
                    job.instrument_id, job.timeframe, window_start, window_end
                )
                page_count = len(page.candles)
                if page_count > window_intervals or page_count == MAX_PROVIDER_RESPONSE_CANDLES:
                    raise BackfillProviderError("unexpected_page_size")
                valid, rejected, out_of_window = self._validate_page(
                    job, page, window_start, window_end
                )
                job = await self._store.save_window(
                    job_id,
                    valid,
                    cursor=window_end,
                    fetched=page_count,
                    rejected=rejected,
                    out_of_window=out_of_window,
                )
                cursor = job.cursor
                if cursor <= window_start or cursor != window_end:
                    raise BackfillProviderError("no_progress")
                if self._cancel_requested.is_set():
                    await self._store.finish(
                        job_id,
                        status=BackfillStatus.CANCELLED,
                        error_code=None,
                        finished_at=self._now(),
                    )
                    return
            await self._store.finish(
                job_id,
                status=BackfillStatus.SUCCEEDED,
                error_code=None,
                finished_at=self._now(),
            )
        except asyncio.CancelledError:
            try:
                await asyncio.shield(
                    self._store.finish(
                        job_id,
                        status=BackfillStatus.CANCELLED,
                        error_code=None,
                        finished_at=self._now(),
                    )
                )
            except BackfillStoreUnavailable:
                logger.error(
                    "Backfill cancellation could not be persisted",
                    extra={"event": "candle_backfill.finish_failed"},
                )
            raise
        except BackfillProviderError as exc:
            await self._finish_failed(job_id, exc.code)
        except BackfillStoreUnavailable:
            await self._finish_failed(job_id, "store_unavailable")
        except Exception as exc:
            logger.error(
                "Historical candle backfill failed",
                extra={"event": "candle_backfill.failed", "error_type": type(exc).__name__},
            )
            await self._finish_failed(job_id, "internal_error")
        finally:
            async with self._lock:
                if self._active_id == job_id:
                    self._active_id = None

    async def _fetch_with_retry(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
    ) -> HistoricalCandlePage:
        transient_attempts = 0
        rate_limit_attempts = 0
        while True:
            await self._wait_for_request_slot()
            failure_code: str | None = None
            try:
                page = await self._provider.fetch_window(
                    instrument_id, timeframe, window_start, window_end
                )
                if not isinstance(page, HistoricalCandlePage):
                    raise BackfillProviderError("invalid_response")
                return page
            except BackfillProviderError as exc:
                if exc.code == "rate_limited":
                    rate_limit_attempts += 1
                    if rate_limit_attempts >= MAX_RATE_LIMIT_ATTEMPTS:
                        raise
                    await self._sleep(self._rate_limit_cooldown)
                    continue
                if exc.code not in {"timeout", "connection_failed"}:
                    raise
                failure_code = exc.code
            except TimeoutError:
                failure_code = "timeout"
            except ConnectionError:
                failure_code = "connection_failed"
            transient_attempts += 1
            if transient_attempts >= 3:
                raise BackfillProviderError(failure_code or "connection_failed") from None
            await self._sleep(0.5 * (2 ** (transient_attempts - 1)))

    async def _wait_for_request_slot(self) -> None:
        now = self._now()
        if self._last_request_at is not None:
            elapsed = (now - self._last_request_at).total_seconds()
            remaining = self._request_interval - elapsed
            if remaining > 0:
                await self._sleep(remaining)
                now = self._now()
        self._last_request_at = now

    def _validate_page(
        self, job: BackfillJob, page: HistoricalCandlePage, start: datetime, end: datetime
    ) -> tuple[list[OHLCVCandle], int, int]:
        candles: list[OHLCVCandle] = []
        rejected = 0
        out_of_window = 0
        seen: set[datetime] = set()
        cutoff = self._now() - self._settlement
        ordered = sorted(page.candles, key=_validation_sort_key)
        for item in ordered:
            open_time = item.open_time
            values = (item.open, item.high, item.low, item.close, item.volume)
            if open_time is None or open_time.utcoffset() is None:
                rejected += 1
                continue
            open_time = open_time.astimezone(UTC)
            if open_time < start or open_time >= end:
                out_of_window += 1
                continue
            if open_time != job.timeframe.interval_start(open_time):
                rejected += 1
                continue
            if open_time + job.timeframe.duration > cutoff:
                out_of_window += 1
                continue
            if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
                rejected += 1
                continue
            open_price, high_price, low_price, close_price, volume = values
            if (
                open_price is None
                or high_price is None
                or low_price is None
                or close_price is None
                or volume is None
            ):
                rejected += 1
                continue
            if (
                min(open_price, high_price, low_price, close_price) <= 0
                or volume < 0
                or low_price > min(open_price, close_price)
                or high_price < max(open_price, close_price)
            ):
                rejected += 1
                continue
            if open_time in seen:
                rejected += 1
                continue
            seen.add(open_time)
            try:
                candles.append(
                    OHLCVCandle(
                        instrument_id=job.instrument_id,
                        timeframe=job.timeframe,
                        open_time=open_time,
                        close_time=job.timeframe.interval_end(open_time),
                        open=open_price,
                        high=high_price,
                        low=low_price,
                        close=close_price,
                        volume=volume,
                        is_final=True,
                        source=HISTORICAL_SOURCE,
                    )
                )
            except ValidationError:
                rejected += 1
        return candles, rejected, out_of_window

    async def _finish_failed(self, job_id: UUID, code: str) -> None:
        try:
            await self._store.finish(
                job_id,
                status=BackfillStatus.FAILED,
                error_code=code,
                finished_at=self._now(),
            )
        except BackfillStoreUnavailable:
            logger.error(
                "Historical candle backfill failure could not be persisted",
                extra={"event": "candle_backfill.finish_failed", "error_code": code},
            )

    def _now(self) -> datetime:
        value = self._clock()
        if value.utcoffset() is None:
            raise ValueError("backfill clock must return an aware datetime")
        return value.astimezone(UTC)

    @staticmethod
    def _matches(job: BackfillJob, request: BackfillRequest) -> bool:
        return (
            job.market == request.market
            and job.instrument_id == request.instrument_id
            and job.timeframe is request.timeframe
            and job.range_start == request.range_start
            and job.range_end == request.range_end
            and job.requested_by == request.requested_by
        )
