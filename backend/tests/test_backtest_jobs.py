"""Offline tests for single-process backtest-job orchestration."""

import asyncio
import threading
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.backtesting.engine import BacktestInputError, BacktestRunError, run_backtest
from app.backtesting.jobs import (
    BACKTEST_SOURCE,
    BacktestAlreadyRunning,
    BacktestJob,
    BacktestJobConflict,
    BacktestJobManager,
    BacktestJobRequest,
    BacktestJobStatus,
    BacktestJobStore,
    BacktestRequestInvalid,
    BacktestRunner,
)
from app.backtesting.models import BacktestConfig, ExecutionAssumptions, SimulationPhase
from app.backtesting.report import (
    BacktestPerformanceReport,
    BacktestReportError,
    build_performance_report,
)
from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators import DEFAULT_INDICATOR_SETTINGS
from app.signals import SignalConfig
from app.strategies import EmaTrendRsiConfig

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=2, seconds=30)
INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000024"))


class MemoryStore:
    def __init__(self, candles: Sequence[OHLCVCandle] = ()) -> None:
        self.jobs: dict[UUID, BacktestJob] = {}
        self.candles = tuple(candles)
        self.events: list[str] = []
        self.fetches: list[tuple[BacktestConfig, datetime, datetime]] = []

    async def create(self, request: BacktestJobRequest, created_at: datetime) -> BacktestJob:
        config = request.config
        job = BacktestJob(
            id=request.job_id,
            market=request.market,
            instrument_id=config.instrument_id,
            timeframe=config.timeframe,
            source=config.source,
            range_start=config.start,
            range_end=config.end,
            status=BacktestJobStatus.QUEUED,
            requested_by=request.requested_by,
            request_payload=request.request_payload,
            created_at=created_at,
            started_at=None,
            finished_at=None,
            error_code=None,
            report_available=False,
        )
        self.events.append("queued")
        self.jobs[job.id] = job
        return job

    async def get(self, job_id: UUID) -> BacktestJob | None:
        return self.jobs.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BacktestJob, ...]:
        ordered = sorted(self.jobs.values(), key=lambda job: job.created_at, reverse=True)
        return tuple(ordered[:limit])

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BacktestJob:
        job = replace(
            self.jobs[job_id],
            status=BacktestJobStatus.RUNNING,
            started_at=started_at,
        )
        self.events.append("running")
        self.jobs[job_id] = job
        return job

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BacktestJobStatus,
        error_code: str | None,
        report: BacktestPerformanceReport | None,
        finished_at: datetime,
    ) -> BacktestJob:
        job = replace(
            self.jobs[job_id],
            status=status,
            error_code=error_code,
            report=report,
            report_available=report is not None,
            finished_at=finished_at,
        )
        self.events.append(status.value)
        self.jobs[job_id] = job
        return job

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        for job_id, job in tuple(self.jobs.items()):
            if job.status in {BacktestJobStatus.QUEUED, BacktestJobStatus.RUNNING}:
                self.jobs[job_id] = replace(
                    job,
                    status=BacktestJobStatus.FAILED,
                    error_code="interrupted",
                    finished_at=finished_at,
                )

    async def list_candles(
        self,
        config: BacktestConfig,
        start: datetime,
        end: datetime,
    ) -> Sequence[OHLCVCandle]:
        self.fetches.append((config, start, end))
        self.events.append("candles")
        return self.candles


def assumptions() -> ExecutionAssumptions:
    return ExecutionAssumptions(
        price_step=Decimal("0.01"),
        quantity_step=Decimal("0.001"),
        minimum_base_quantity=Decimal("0.001"),
        minimum_quote_notional=Decimal("5"),
        taker_fee_rate=Decimal("0.001"),
        spread_fraction=Decimal("0.001"),
        slippage_fraction=Decimal("0.001"),
    )


def request(
    *,
    job_id: UUID | None = None,
    start: datetime = T0,
    end: datetime = T0 + timedelta(minutes=2),
    starting_cash: Decimal = Decimal("1000"),
) -> BacktestJobRequest:
    return BacktestJobRequest(
        job_id=uuid4() if job_id is None else job_id,
        market="BTC-EUR",
        instrument_id=INSTRUMENT_ID,
        quote_asset="EUR",
        start=start,
        end=end,
        starting_cash=starting_cash,
        desired_quantity=Decimal("1"),
        assumptions=assumptions(),
        requested_by="offline-test",
    )


def candle_series(config: BacktestConfig) -> tuple[OHLCVCandle, ...]:
    start = config.start - (DEFAULT_INDICATOR_SETTINGS.warmup_intervals * config.timeframe.duration)
    count = (config.end - start) // config.timeframe.duration
    return tuple(
        OHLCVCandle(
            instrument_id=config.instrument_id,
            timeframe=config.timeframe,
            open_time=start + index * config.timeframe.duration,
            close_time=start + (index + 1) * config.timeframe.duration,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("10"),
            is_final=True,
            source=BACKTEST_SOURCE,
        )
        for index in range(count)
    )


def report_for(config: BacktestConfig, candles: Sequence[OHLCVCandle]) -> BacktestPerformanceReport:
    result = run_backtest(
        config,
        candles,
        indicator_settings=DEFAULT_INDICATOR_SETTINGS,
    )
    return build_performance_report(result)


def manager(
    store: BacktestJobStore,
    *,
    runner: BacktestRunner | None = None,
    max_intervals: int = 200_000,
) -> BacktestJobManager:
    if runner is None:
        return BacktestJobManager(
            store,
            max_intervals=max_intervals,
            utc_clock=lambda: NOW,
        )
    return BacktestJobManager(
        store,
        max_intervals=max_intervals,
        utc_clock=lambda: NOW,
        runner=runner,
    )


async def test_job_persists_queued_then_runs_real_engine_and_saves_compact_report() -> None:
    job_request = request()
    store = MemoryStore(candle_series(job_request.config))
    main_thread = threading.get_ident()
    runner_threads: list[int] = []
    running_states: list[BacktestJobStatus] = []

    def runner(config: BacktestConfig, candles: Sequence[OHLCVCandle]) -> BacktestPerformanceReport:
        runner_threads.append(threading.get_ident())
        running_states.append(store.jobs[job_request.job_id].status)
        return report_for(config, candles)

    job_manager = manager(store, runner=runner)
    queued, created = await job_manager.create(job_request)

    assert created is True
    assert queued.status is BacktestJobStatus.QUEUED
    assert store.events == ["queued"]
    await job_manager.shutdown()

    finished = store.jobs[job_request.job_id]
    assert store.events == ["queued", "running", "candles", "succeeded"]
    assert running_states == [BacktestJobStatus.RUNNING]
    assert runner_threads and runner_threads[0] != main_thread
    assert finished.status is BacktestJobStatus.SUCCEEDED
    assert finished.report is not None
    assert finished.report_available is True
    assert finished.report.strategy_id == "ema_trend_rsi"
    assert finished.report.strategy_version == "1.0.0"
    assert finished.report.strategy_config == EmaTrendRsiConfig()
    assert finished.report.signal_config == SignalConfig()
    assert finished.report.indicator_settings == DEFAULT_INDICATOR_SETTINGS
    assert finished.report.config.assumptions == job_request.assumptions
    assert len(store.fetches) == 1
    fetched_config, fetched_start, fetched_end = store.fetches[0]
    assert fetched_config.instrument_id == INSTRUMENT_ID
    assert fetched_config.source == BACKTEST_SOURCE
    assert fetched_config.timeframe is TimeFrame.M1
    assert fetched_start == job_request.config.start - timedelta(
        minutes=DEFAULT_INDICATOR_SETTINGS.warmup_intervals
    )
    assert fetched_end == job_request.config.end


async def test_idempotency_exclusivity_and_shutdown_wait_for_running_runner() -> None:
    first_request = request()
    store = MemoryStore(candle_series(first_request.config))
    runner_started = threading.Event()
    release_runner = threading.Event()

    def blocked_runner(
        config: BacktestConfig, candles: Sequence[OHLCVCandle]
    ) -> BacktestPerformanceReport:
        runner_started.set()
        release_runner.wait()
        return report_for(config, candles)

    job_manager = manager(store, runner=blocked_runner)
    queued, created = await job_manager.create(first_request)
    assert queued.status is BacktestJobStatus.QUEUED and created
    assert await asyncio.to_thread(runner_started.wait, 2)

    repeated, repeated_created = await job_manager.create(first_request)
    assert repeated.status is BacktestJobStatus.RUNNING
    assert repeated_created is False
    with pytest.raises(BacktestJobConflict):
        await job_manager.create(replace(first_request, starting_cash=Decimal("2000")))
    with pytest.raises(BacktestAlreadyRunning):
        await job_manager.create(request())

    shutdown = asyncio.create_task(job_manager.shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release_runner.set()
    await shutdown
    assert store.jobs[first_request.job_id].status is BacktestJobStatus.SUCCEEDED


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("empty", "no_candles"),
        ("short_warmup", "incomplete_candle_series"),
        ("gap", "incomplete_candle_series"),
        ("duplicate", "incomplete_candle_series"),
        ("zero_volume", "incomplete_candle_series"),
        ("wrong_instrument", "incomplete_candle_series"),
        ("wrong_source", "incomplete_candle_series"),
        ("wrong_timeframe", "incomplete_candle_series"),
        ("open_candle", "incomplete_candle_series"),
    ],
)
async def test_invalid_candle_coverage_fails_without_a_report(
    mutation: str, expected_code: str
) -> None:
    job_request = request()
    candles = list(candle_series(job_request.config))
    if mutation == "empty":
        candles = []
    elif mutation == "short_warmup":
        candles = candles[1:]
    elif mutation == "gap":
        del candles[25]
    elif mutation == "duplicate":
        candles[25] = candles[24]
    elif mutation == "zero_volume":
        candles[25] = candles[25].model_copy(update={"volume": Decimal(0)})
    elif mutation == "wrong_instrument":
        candles[25] = candles[25].model_copy(update={"instrument_id": InstrumentId(uuid4())})
    elif mutation == "wrong_source":
        candles[25] = candles[25].model_copy(update={"source": "bitvavo"})
    elif mutation == "wrong_timeframe":
        candles[25] = candles[25].model_copy(update={"timeframe": TimeFrame.M5})
    elif mutation == "open_candle":
        candles[25] = candles[25].model_copy(update={"is_final": False})

    store = MemoryStore(candles)
    job_manager = manager(store, runner=lambda *_: pytest.fail("runner must not execute"))
    await job_manager.create(job_request)
    await job_manager.shutdown()

    failed = store.jobs[job_request.job_id]
    assert failed.status is BacktestJobStatus.FAILED
    assert failed.error_code == expected_code
    assert failed.report is None
    assert failed.report_available is False


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (BacktestInputError("private input detail"), "invalid_backtest_input"),
        (
            BacktestRunError(
                "private simulation detail",
                candle_open_time=T0,
                phase=SimulationPhase.CLOSE,
            ),
            "simulation_failed",
        ),
        (BacktestReportError("private report detail"), "report_failed"),
        (RuntimeError("private unexpected detail"), "internal_error"),
    ],
)
async def test_runner_errors_use_fixed_codes_and_never_save_partial_reports(
    error: Exception, expected_code: str
) -> None:
    job_request = request()
    store = MemoryStore(candle_series(job_request.config))

    def failing_runner(
        _config: BacktestConfig, _candles: Sequence[OHLCVCandle]
    ) -> BacktestPerformanceReport:
        raise error

    job_manager = manager(store, runner=failing_runner)
    await job_manager.create(job_request)
    await job_manager.shutdown()

    failed = store.jobs[job_request.job_id]
    assert failed.status is BacktestJobStatus.FAILED
    assert failed.error_code == expected_code
    assert failed.report is None
    assert failed.report_available is False


async def test_startup_marks_old_queued_and_running_jobs_interrupted() -> None:
    store = MemoryStore()
    queued_request = request()
    running_request = request()
    await store.create(queued_request, NOW - timedelta(minutes=2))
    await store.create(running_request, NOW - timedelta(minutes=1))
    store.jobs[running_request.job_id] = replace(
        store.jobs[running_request.job_id],
        status=BacktestJobStatus.RUNNING,
        started_at=NOW - timedelta(seconds=30),
    )

    await manager(store).startup()

    assert {job.error_code for job in store.jobs.values()} == {"interrupted"}
    assert {job.status for job in store.jobs.values()} == {BacktestJobStatus.FAILED}
    assert all(job.report is None for job in store.jobs.values())


async def test_request_boundaries_and_utc_normalization() -> None:
    offset = timezone(timedelta(hours=2))
    job_request = request(
        start=(T0 + timedelta(hours=2)).astimezone(offset),
        end=(T0 + timedelta(hours=2, minutes=2)).astimezone(offset),
    )
    store = MemoryStore()
    job_manager = manager(store, max_intervals=2)
    assert job_request.config.start == T0 + timedelta(hours=2)
    assert job_request.config.end == T0 + timedelta(hours=2, minutes=2)
    await job_manager.create(job_request)
    await job_manager.shutdown()

    at_current_minute = request(
        start=NOW.replace(second=0, microsecond=0) - timedelta(minutes=2),
        end=NOW.replace(second=0, microsecond=0),
    )
    with pytest.raises(BacktestRequestInvalid, match="end_not_finalizable"):
        await manager(MemoryStore()).create(at_current_minute)

    too_long = request(end=T0 + timedelta(minutes=3))
    with pytest.raises(BacktestRequestInvalid, match="range_too_large"):
        await manager(MemoryStore(), max_intervals=2).create(too_long)

    earliest = datetime.min.replace(tzinfo=UTC) + (
        DEFAULT_INDICATOR_SETTINGS.warmup_intervals * timedelta(minutes=1)
    )
    too_early_store = MemoryStore()
    with pytest.raises(BacktestRequestInvalid, match="warmup_out_of_range"):
        await manager(too_early_store).create(
            request(start=earliest - timedelta(minutes=1), end=earliest + timedelta(minutes=1))
        )
    assert too_early_store.jobs == {}


async def test_financial_normalization_preserves_exact_boundary_values() -> None:
    job_request = replace(
        request(),
        starting_cash=Decimal("9" * 64 + "e64"),
        desired_quantity=Decimal("1e-64"),
        assumptions=assumptions().model_copy(update={"price_step": Decimal("1e-64")}),
    )

    payload = job_request.request_payload

    assert payload["starting_cash"] == "9" * 64 + "0" * 64
    assert payload["desired_quantity"] == "0." + "0" * 63 + "1"
    assert payload["assumptions"] == (
        job_request.assumptions.model_dump(mode="json") | {"price_step": "0." + "0" * 63 + "1"}
    )


@pytest.mark.parametrize("value", ["1e65", "1e-65", "9" * 65])
async def test_manager_rejects_financial_limits_before_persistence(value: str) -> None:
    store = MemoryStore()
    job_request = replace(request(), starting_cash=Decimal(value))

    with pytest.raises(ValueError, match="precision or exponent"):
        await manager(store).create(job_request)

    assert store.events == []
    assert store.jobs == {}
