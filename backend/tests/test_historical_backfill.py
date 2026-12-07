"""Provider-independent backfill orchestration tests; no network or database."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import pytest

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.market_data.candles.backfill import (
    BackfillAlreadyRunning,
    BackfillJob,
    BackfillProviderError,
    BackfillRequest,
    BackfillStatus,
    HistoricalBackfillManager,
    HistoricalCandle,
    HistoricalCandlePage,
    HistoricalCandleProvider,
)

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
INSTRUMENT_ID = InstrumentId(uuid4())


class FakeClock:
    def __init__(self, value: datetime) -> None:
        self.value = value
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.value

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += timedelta(seconds=seconds)


class MemoryStore:
    def __init__(self) -> None:
        self.jobs: dict[UUID, BackfillJob] = {}
        self.candles: dict[tuple[object, ...], OHLCVCandle] = {}

    async def create(self, request: BackfillRequest, created_at: datetime) -> BackfillJob:
        job = BackfillJob(
            id=request.job_id,
            market=request.market,
            instrument_id=request.instrument_id,
            timeframe=request.timeframe,
            source="bitvavo_history",
            range_start=request.range_start,
            range_end=request.range_end,
            status=BackfillStatus.QUEUED,
            cursor=request.range_start,
            fetched_count=0,
            inserted_count=0,
            duplicate_count=0,
            rejected_count=0,
            out_of_window_count=0,
            error_code=None,
            requested_by=request.requested_by,
            created_at=created_at,
            started_at=None,
            finished_at=None,
        )
        self.jobs[job.id] = job
        return job

    async def get(self, job_id: UUID) -> BackfillJob | None:
        return self.jobs.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BackfillJob, ...]:
        return tuple(sorted(self.jobs.values(), key=lambda job: job.created_at, reverse=True)[:limit])

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BackfillJob:
        job = replace(
            self.jobs[job_id],
            status=BackfillStatus.RUNNING,
            started_at=started_at,
        )
        self.jobs[job_id] = job
        return job

    async def save_window(
        self,
        job_id: UUID,
        candles: Sequence[OHLCVCandle],
        *,
        cursor: datetime,
        fetched: int,
        rejected: int,
        out_of_window: int,
    ) -> BackfillJob:
        inserted = 0
        duplicates = 0
        for candle in candles:
            key = (candle.instrument_id, candle.timeframe, candle.open_time, candle.source)
            if key in self.candles:
                duplicates += 1
            else:
                self.candles[key] = candle
                inserted += 1
        job = replace(
            self.jobs[job_id],
            cursor=cursor,
            fetched_count=self.jobs[job_id].fetched_count + fetched,
            inserted_count=self.jobs[job_id].inserted_count + inserted,
            duplicate_count=self.jobs[job_id].duplicate_count + duplicates,
            rejected_count=self.jobs[job_id].rejected_count + rejected,
            out_of_window_count=self.jobs[job_id].out_of_window_count + out_of_window,
        )
        self.jobs[job_id] = job
        return job

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BackfillStatus,
        error_code: str | None,
        finished_at: datetime,
    ) -> BackfillJob:
        job = replace(
            self.jobs[job_id], status=status, error_code=error_code, finished_at=finished_at
        )
        self.jobs[job_id] = job
        return job

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        for job_id, job in tuple(self.jobs.items()):
            if job.status in {BackfillStatus.QUEUED, BackfillStatus.RUNNING}:
                self.jobs[job_id] = replace(
                    job,
                    status=BackfillStatus.FAILED,
                    error_code="interrupted",
                    finished_at=finished_at,
                )


class FakeProvider:
    def __init__(
        self,
        fetch: Callable[
            [InstrumentId, TimeFrame, datetime, datetime], HistoricalCandlePage
        ],
    ) -> None:
        self.fetch = fetch
        self.windows: list[tuple[datetime, datetime]] = []

    async def fetch_window(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
        /,
    ) -> HistoricalCandlePage:
        self.windows.append((window_start, window_end))
        return self.fetch(instrument_id, timeframe, window_start, window_end)


def candle_row(
    open_time: datetime,
    *,
    open: Decimal | None = Decimal("100"),
    high: Decimal | None = Decimal("102"),
    low: Decimal | None = Decimal("99"),
    close: Decimal | None = Decimal("101"),
    volume: Decimal | None = Decimal("2.5"),
) -> HistoricalCandle:
    return HistoricalCandle(open_time, open, high, low, close, volume)


def manager(
    store: MemoryStore,
    provider: HistoricalCandleProvider,
    clock: FakeClock,
) -> HistoricalBackfillManager:
    return HistoricalBackfillManager(
        store,
        provider,
        settlement_seconds=60,
        request_interval_seconds=0.25,
        rate_limit_cooldown_seconds=900,
        clock=clock.now,
        sleep=clock.sleep,
    )


async def start_job(
    service: HistoricalBackfillManager,
    *,
    start: datetime,
    end: datetime,
    job_id: UUID | None = None,
) -> BackfillJob:
    job, created = await service.create(
        BackfillRequest(
            job_id=uuid4() if job_id is None else job_id,
            market="BTC-EUR",
            instrument_id=INSTRUMENT_ID,
            timeframe=TimeFrame.M1,
            range_start=start,
            range_end=end,
            requested_by="operator",
        )
    )
    assert created
    return job


async def wait_for_job(service: HistoricalBackfillManager) -> None:
    task = service._task
    assert task is not None
    await task


@pytest.mark.parametrize(
    ("include_start", "include_end"),
    [(True, True), (True, False), (False, True), (False, False)],
)
async def test_window_boundaries_are_identical_for_all_server_inclusivity_modes(
    include_start: bool, include_end: bool
) -> None:
    end = T0 + timedelta(minutes=2001)
    all_times = tuple(T0 + timedelta(minutes=i) for i in range(2001))
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()

    def fetch(
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
    ) -> HistoricalCandlePage:
        request_start = window_start - timedelta(milliseconds=1)
        request_end = window_end - timedelta(milliseconds=1)
        selected = [
            timestamp
            for timestamp in all_times
            if (timestamp >= request_start if include_start else timestamp > request_start)
            and (timestamp <= request_end if include_end else timestamp < request_end)
        ]
        return HistoricalCandlePage(tuple(candle_row(timestamp) for timestamp in selected))

    fake_provider = FakeProvider(fetch)
    service = manager(store, fake_provider, clock)
    job = await start_job(service, start=T0, end=end)
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None and result.status is BackfillStatus.SUCCEEDED
    assert len(fake_provider.windows) == 3
    assert all(
        0 < (window_end - window_start) // TimeFrame.M1.duration <= 1000
        for window_start, window_end in fake_provider.windows
    )
    saved_times = sorted(candle.open_time for candle in store.candles.values())
    assert saved_times == list(all_times)
    assert result.inserted_count == 2001
    assert result.out_of_window_count == 0


async def test_open_or_unsettled_candle_is_counted_out_of_window() -> None:
    start = T0
    end = T0 + timedelta(minutes=4)
    clock = FakeClock(T0 + timedelta(minutes=4))
    store = MemoryStore()

    def fetch(
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
    ) -> HistoricalCandlePage:
        return HistoricalCandlePage(
            (candle_row(T0 + timedelta(minutes=2)), candle_row(T0 + timedelta(minutes=3)))
        )

    service = manager(store, FakeProvider(fetch), clock)
    job = await start_job(service, start=start, end=end)
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None and result.status is BackfillStatus.SUCCEEDED
    assert result.inserted_count == 1
    assert result.out_of_window_count == 1
    assert [item.open_time for item in store.candles.values()] == [T0 + timedelta(minutes=2)]


async def test_missing_trade_intervals_are_not_synthesized() -> None:
    end = T0 + timedelta(minutes=4)
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()
    timestamps = (T0, T0 + timedelta(minutes=2))
    provider = FakeProvider(
        lambda *_: HistoricalCandlePage(tuple(candle_row(ts) for ts in timestamps))
    )
    service = manager(
        store, provider, clock
    )
    job = await start_job(service, start=T0, end=end)
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None and result.status is BackfillStatus.SUCCEEDED
    assert result.inserted_count == 2
    assert sorted(candle.open_time for candle in store.candles.values()) == list(timestamps)


async def test_invalid_ohlc_alignment_duplicates_and_decimal_types_are_rejected() -> None:
    end = T0 + timedelta(minutes=6)
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()

    def fetch(
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
    ) -> HistoricalCandlePage:
        return HistoricalCandlePage(
            (
                candle_row(T0),
                candle_row(T0),
                candle_row(T0 + timedelta(minutes=1), low=Decimal("101")),
                candle_row(T0 + timedelta(minutes=2, seconds=1)),
                candle_row(T0 + timedelta(minutes=3), open=Decimal("NaN")),
                candle_row(T0 + timedelta(minutes=4), volume=None),
                candle_row(T0 + timedelta(minutes=5), close=cast(Decimal, 100.0)),
                candle_row(datetime(2026, 1, 5, 10, 5)),
                candle_row(end),
            )
        )

    service = manager(store, FakeProvider(fetch), clock)
    job = await start_job(service, start=T0, end=end)
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None
    assert (result.fetched_count, result.inserted_count) == (9, 1)
    assert result.rejected_count == 7
    assert result.out_of_window_count == 1


@pytest.mark.parametrize("count", [1001, 1440])
async def test_oversized_provider_page_fails_without_advancing_cursor(count: int) -> None:
    end = T0 + timedelta(minutes=1000)
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()
    page = HistoricalCandlePage(tuple(candle_row(T0) for _ in range(count)))
    service = manager(store, FakeProvider(lambda *_: page), clock)
    job = await start_job(service, start=T0, end=end)
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None
    assert result.status is BackfillStatus.FAILED
    assert result.error_code == "unexpected_page_size"
    assert result.cursor == T0


async def test_retry_backoff_rate_limit_and_fixed_timeout_failure() -> None:
    clock = FakeClock(T0 + timedelta(days=2))
    store = MemoryStore()
    attempts = 0

    class AsyncFakeProvider:
        async def fetch_window(
            self,
            instrument_id: InstrumentId,
            timeframe: TimeFrame,
            window_start: datetime,
            window_end: datetime,
            /,
        ) -> HistoricalCandlePage:
            nonlocal attempts
            attempts += 1
            raise BackfillProviderError("timeout")

    service = HistoricalBackfillManager(
        store,
        AsyncFakeProvider(),
        settlement_seconds=60,
        request_interval_seconds=0.25,
        rate_limit_cooldown_seconds=900,
        clock=clock.now,
        sleep=clock.sleep,
    )
    job = await start_job(service, start=T0, end=T0 + timedelta(minutes=1))
    await wait_for_job(service)
    result = await service.get(job.id)

    assert result is not None and result.status is BackfillStatus.FAILED
    assert result.error_code == "timeout"
    assert attempts == 3
    assert clock.sleeps[:2] == [0.5, 1.0]


async def test_rate_limit_waits_then_retries() -> None:
    clock = FakeClock(T0 + timedelta(days=2))
    store = MemoryStore()
    attempts = 0

    class AsyncFakeProvider:
        async def fetch_window(
            self,
            instrument_id: InstrumentId,
            timeframe: TimeFrame,
            window_start: datetime,
            window_end: datetime,
            /,
        ) -> HistoricalCandlePage:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise BackfillProviderError("rate_limited")
            return HistoricalCandlePage(())

    service = HistoricalBackfillManager(
        store,
        AsyncFakeProvider(),
        settlement_seconds=60,
        request_interval_seconds=0.25,
        rate_limit_cooldown_seconds=900,
        clock=clock.now,
        sleep=clock.sleep,
    )
    job = await start_job(service, start=T0, end=T0 + timedelta(minutes=1))
    await wait_for_job(service)
    result = await service.get(job.id)

    assert result is not None and result.status is BackfillStatus.SUCCEEDED
    assert attempts == 2
    assert clock.sleeps[0] == 900


async def test_repeated_rate_limits_fail_after_bounded_attempts() -> None:
    clock = FakeClock(T0 + timedelta(days=2))
    store = MemoryStore()
    attempts = 0

    class RateLimitedProvider:
        async def fetch_window(
            self,
            instrument_id: InstrumentId,
            timeframe: TimeFrame,
            window_start: datetime,
            window_end: datetime,
            /,
        ) -> HistoricalCandlePage:
            nonlocal attempts
            attempts += 1
            raise BackfillProviderError("rate_limited")

    service = HistoricalBackfillManager(
        store,
        RateLimitedProvider(),
        settlement_seconds=60,
        request_interval_seconds=0.25,
        rate_limit_cooldown_seconds=900,
        clock=clock.now,
        sleep=clock.sleep,
    )
    job = await start_job(service, start=T0, end=T0 + timedelta(minutes=1))
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None and result.status is BackfillStatus.FAILED
    assert result.error_code == "rate_limited"
    assert attempts == 3
    assert clock.sleeps == [900, 900]


async def test_cancel_stops_after_the_current_window_is_committed() -> None:
    end = T0 + timedelta(minutes=1001)
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()
    entered = asyncio.Event()
    release = asyncio.Event()

    class PausedProvider:
        async def fetch_window(
            self,
            instrument_id: InstrumentId,
            timeframe: TimeFrame,
            window_start: datetime,
            window_end: datetime,
            /,
        ) -> HistoricalCandlePage:
            entered.set()
            await release.wait()
            return HistoricalCandlePage(())

    service = manager(store, PausedProvider(), clock)
    job = await start_job(service, start=T0, end=end)
    await entered.wait()
    await service.cancel(job.id)
    release.set()
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None and result.status is BackfillStatus.CANCELLED
    assert result.cursor == T0 + timedelta(minutes=1000)


async def test_same_range_second_job_counts_first_writer_wins_duplicates() -> None:
    end = T0 + timedelta(minutes=1)
    clock = FakeClock(end + timedelta(minutes=1))
    store = MemoryStore()
    page = HistoricalCandlePage((candle_row(T0),))
    service = manager(store, FakeProvider(lambda *_: page), clock)
    first = await start_job(service, start=T0, end=end)
    await wait_for_job(service)
    second = await start_job(service, start=T0, end=end)
    await wait_for_job(service)

    result = await service.get(second.id)
    assert result is not None and result.status is BackfillStatus.SUCCEEDED
    assert result.inserted_count == 0
    assert result.duplicate_count == 1
    assert store.candles[(INSTRUMENT_ID, TimeFrame.M1, T0, "bitvavo_history")].close == Decimal(
        "101"
    )
    assert (await service.get(first.id)) is not None


async def test_second_job_is_rejected_while_one_is_active() -> None:
    clock = FakeClock(T0 + timedelta(days=2))
    store = MemoryStore()
    entered = asyncio.Event()
    release = asyncio.Event()

    class PausedProvider:
        async def fetch_window(
            self,
            instrument_id: InstrumentId,
            timeframe: TimeFrame,
            window_start: datetime,
            window_end: datetime,
            /,
        ) -> HistoricalCandlePage:
            entered.set()
            await release.wait()
            return HistoricalCandlePage(())

    service = manager(store, PausedProvider(), clock)
    await start_job(service, start=T0, end=T0 + timedelta(minutes=1))
    await entered.wait()
    with pytest.raises(BackfillAlreadyRunning):
        await start_job(service, start=T0, end=T0 + timedelta(minutes=2))
    release.set()
    await wait_for_job(service)


async def test_startup_marks_queued_and_running_jobs_interrupted() -> None:
    clock = FakeClock(T0)
    store = MemoryStore()
    queued = await store.create(
        BackfillRequest(
            uuid4(),
            "BTC-EUR",
            INSTRUMENT_ID,
            TimeFrame.M1,
            T0,
            T0 + timedelta(days=1),
            "op",
        ),
        T0,
    )
    running = await store.create(
        BackfillRequest(
            uuid4(),
            "BTC-EUR",
            INSTRUMENT_ID,
            TimeFrame.M1,
            T0,
            T0 + timedelta(days=1),
            "op",
        ),
        T0,
    )
    store.jobs[running.id] = replace(running, status=BackfillStatus.RUNNING)
    service = manager(store, FakeProvider(lambda *_: HistoricalCandlePage(())), clock)

    await service.startup()

    for existing in (queued, running):
        result = await service.get(existing.id)
        assert result is not None
        assert result.status is BackfillStatus.FAILED
        assert result.error_code == "interrupted"


async def test_non_advancing_store_cursor_fails_with_no_progress() -> None:
    class StagnantStore(MemoryStore):
        saves = 0

        async def save_window(
            self,
            job_id: UUID,
            candles: Sequence[OHLCVCandle],
            *,
            cursor: datetime,
            fetched: int,
            rejected: int,
            out_of_window: int,
        ) -> BackfillJob:
            self.saves += 1
            if self.saves == 2:
                return self.jobs[job_id]
            return await super().save_window(
                job_id,
                candles,
                cursor=cursor,
                fetched=fetched,
                rejected=rejected,
                out_of_window=out_of_window,
            )

    store = StagnantStore()
    clock = FakeClock(T0 + timedelta(days=2))
    service = manager(store, FakeProvider(lambda *_: HistoricalCandlePage(())), clock)
    job = await start_job(service, start=T0, end=T0 + timedelta(minutes=1001))
    await wait_for_job(service)

    result = await service.get(job.id)
    assert result is not None
    assert result.status is BackfillStatus.FAILED
    assert result.error_code == "no_progress"
    assert result.cursor == T0 + timedelta(minutes=1000)
