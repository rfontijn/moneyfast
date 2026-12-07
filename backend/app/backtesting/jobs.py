"""Single-process orchestration for persisted offline backtest jobs."""

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.backtesting.engine import (
    BacktestInputError,
    BacktestRunError,
    run_backtest,
)
from app.backtesting.models import BacktestConfig, ExecutionAssumptions
from app.backtesting.report import (
    BacktestPerformanceReport,
    BacktestReportError,
    build_performance_report,
)
from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.domain.market.values import AssetCode
from app.indicators import DEFAULT_INDICATOR_SETTINGS
from app.signals import SignalEngine
from app.strategies import EmaTrendRsiConfig, EmaTrendRsiStrategy

logger = logging.getLogger(__name__)

BACKTEST_SOURCE = "bitvavo_history"
BACKTEST_TIMEFRAME = TimeFrame.M1
MAX_FINANCIAL_DIGITS = 64
MAX_FINANCIAL_EXPONENT = 64


class BacktestJobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class BacktestStoreUnavailable(RuntimeError):
    """The persisted job or candle store could not be used."""


class BacktestJobConflict(RuntimeError):
    """A client job ID was reused with a different normalized request."""


class BacktestAlreadyRunning(RuntimeError):
    """A different job is already active in this process."""


class BacktestRequestInvalid(ValueError):
    """A request violates a fixed backtest-job boundary."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _CandleSeriesInvalid(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def validate_backtest_decimal(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("backtest financial values must be finite")
    parts = value.as_tuple()
    if (
        len(parts.digits) > MAX_FINANCIAL_DIGITS
        or not isinstance(parts.exponent, int)
        or not -MAX_FINANCIAL_EXPONENT <= parts.exponent <= MAX_FINANCIAL_EXPONENT
    ):
        raise ValueError("backtest financial precision or exponent exceeds the limit")
    return value


def normalized_request_payload(
    *,
    job_id: UUID,
    market: str,
    timeframe: TimeFrame,
    start: datetime,
    end: datetime,
    starting_cash: Decimal,
    desired_quantity: Decimal,
    assumptions: ExecutionAssumptions,
    actor: str,
) -> dict[str, object]:
    def decimal_text(value: Decimal) -> str:
        validate_backtest_decimal(value)
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in {"", "-0"} else text

    return {
        "job_id": str(job_id),
        "market": market,
        "timeframe": timeframe.value,
        "start": start.astimezone(UTC).isoformat(),
        "end": end.astimezone(UTC).isoformat(),
        "starting_cash": decimal_text(starting_cash),
        "desired_quantity": decimal_text(desired_quantity),
        "assumptions": {
            key: decimal_text(value) if isinstance(value, Decimal) else value
            for key, value in assumptions.model_dump(mode="python").items()
        },
        "actor": actor,
    }


@dataclass(frozen=True, slots=True)
class BacktestJobRequest:
    job_id: UUID
    market: str
    instrument_id: InstrumentId
    quote_asset: AssetCode
    start: datetime
    end: datetime
    starting_cash: Decimal
    desired_quantity: Decimal
    assumptions: ExecutionAssumptions
    requested_by: str

    @property
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            instrument_id=self.instrument_id,
            source=BACKTEST_SOURCE,
            timeframe=BACKTEST_TIMEFRAME,
            quote_asset=self.quote_asset,
            start=self.start,
            end=self.end,
            starting_cash=self.starting_cash,
            desired_quantity=self.desired_quantity,
            assumptions=self.assumptions,
        )

    @property
    def request_payload(self) -> dict[str, object]:
        config = self.config
        return normalized_request_payload(
            job_id=self.job_id,
            market=self.market,
            timeframe=config.timeframe,
            start=config.start,
            end=config.end,
            starting_cash=config.starting_cash,
            desired_quantity=config.desired_quantity,
            assumptions=self.assumptions,
            actor=self.requested_by,
        )


@dataclass(frozen=True, slots=True)
class BacktestJob:
    id: UUID
    market: str
    instrument_id: InstrumentId
    timeframe: TimeFrame
    source: str
    range_start: datetime
    range_end: datetime
    status: BacktestJobStatus
    requested_by: str
    request_payload: dict[str, object]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_code: str | None
    report_available: bool
    report: BacktestPerformanceReport | None = None


class BacktestJobStore(Protocol):
    async def create(self, request: BacktestJobRequest, created_at: datetime) -> BacktestJob: ...

    async def get(self, job_id: UUID) -> BacktestJob | None: ...

    async def list_recent(self, limit: int) -> tuple[BacktestJob, ...]: ...

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BacktestJob: ...

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BacktestJobStatus,
        error_code: str | None,
        report: BacktestPerformanceReport | None,
        finished_at: datetime,
    ) -> BacktestJob: ...

    async def interrupt_open_jobs(self, finished_at: datetime) -> None: ...

    async def list_candles(
        self,
        config: BacktestConfig,
        start: datetime,
        end: datetime,
    ) -> Sequence[OHLCVCandle]: ...


BacktestRunner = Callable[[BacktestConfig, Sequence[OHLCVCandle]], BacktestPerformanceReport]
UtcClock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _warmup_start(config: BacktestConfig) -> datetime:
    try:
        return config.start - (
            DEFAULT_INDICATOR_SETTINGS.warmup_intervals * config.timeframe.duration
        )
    except OverflowError:
        raise BacktestRequestInvalid("warmup_out_of_range") from None


def _run_and_report(
    config: BacktestConfig, candles: Sequence[OHLCVCandle]
) -> BacktestPerformanceReport:
    result = run_backtest(
        config,
        candles,
        strategy=EmaTrendRsiStrategy(),
        indicator_settings=DEFAULT_INDICATOR_SETTINGS,
        signal_engine=SignalEngine(),
    )
    return build_performance_report(result)


def validate_performance_report_json(serialized: str) -> BacktestPerformanceReport:
    """Validate persisted JSON while restoring the one supported concrete strategy config."""
    try:
        payload = json.loads(serialized)
        if not isinstance(payload, dict):
            raise BacktestReportError("The backtest report is not an object.")
        strategy_data = payload.get("strategy_config")
        if not isinstance(strategy_data, dict):
            raise BacktestReportError("The backtest strategy configuration is invalid.")
        strategy_config = EmaTrendRsiConfig.model_validate_json(
            json.dumps(strategy_data, allow_nan=False)
        )
        payload["strategy_config"] = {}
        report = BacktestPerformanceReport.model_validate_json(json.dumps(payload, allow_nan=False))
    except BacktestReportError:
        raise
    except TypeError, ValueError, ValidationError:
        raise BacktestReportError("The stored backtest report is invalid.") from None

    strategy = EmaTrendRsiStrategy()
    if (
        report.strategy_id != strategy.strategy_id
        or report.strategy_version != strategy.version
        or strategy_config != strategy.config
        or report.signal_config != SignalEngine().config
        or report.indicator_settings != DEFAULT_INDICATOR_SETTINGS
        or report.config.source != BACKTEST_SOURCE
        or report.config.timeframe is not BACKTEST_TIMEFRAME
        or report.warmup_candle_count != DEFAULT_INDICATOR_SETTINGS.warmup_intervals
        or report.trading_candle_count
        != (report.config.end - report.config.start) // report.config.timeframe.duration
        or report.data_start
        != report.config.start
        - DEFAULT_INDICATOR_SETTINGS.warmup_intervals * report.config.timeframe.duration
    ):
        raise BacktestReportError("The stored report does not match the supported backtest.")
    return report.model_copy(update={"strategy_config": strategy_config})


class BacktestJobManager:
    """Owns one background task; multiple processes or replicas are not coordinated."""

    def __init__(
        self,
        store: BacktestJobStore,
        *,
        max_intervals: int,
        utc_clock: UtcClock = _utc_now,
        runner: BacktestRunner = _run_and_report,
    ) -> None:
        self._store = store
        self._max_intervals = max_intervals
        self._utc_clock = utc_clock
        self._runner = runner
        self._lock = asyncio.Lock()
        self._active_job_id: UUID | None = None
        self._task: asyncio.Task[None] | None = None

    def utc_now(self) -> datetime:
        value = self._utc_clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("The injected backtest clock must return an aware datetime")
        return value.astimezone(UTC)

    async def startup(self) -> None:
        await self._store.interrupt_open_jobs(self.utc_now())

    async def shutdown(self) -> None:
        task = self._task
        if task is not None:
            await task

    async def create(self, request: BacktestJobRequest) -> tuple[BacktestJob, bool]:
        config = request.config
        payload = request.request_payload
        now = self.utc_now()
        async with self._lock:
            existing = await self._store.get(request.job_id)
            if existing is not None:
                if existing.request_payload != payload:
                    raise BacktestJobConflict
                return existing, False
            self._validate_request(config, now)
            if self._active_job_id is not None:
                raise BacktestAlreadyRunning

            job = await self._store.create(request, now)
            self._active_job_id = request.job_id
            self._task = asyncio.create_task(
                self._execute(request),
                name=f"backtest-{request.job_id}",
            )
            return job, True

    async def get(self, job_id: UUID) -> BacktestJob | None:
        return await self._store.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BacktestJob, ...]:
        return await self._store.list_recent(limit)

    def _validate_request(self, config: BacktestConfig, now: datetime) -> None:
        if config.timeframe is not BACKTEST_TIMEFRAME:
            raise BacktestRequestInvalid("unsupported_timeframe")
        if config.source != BACKTEST_SOURCE:
            raise BacktestRequestInvalid("unsupported_source")
        if config.start >= config.end:
            raise BacktestRequestInvalid("invalid_range")
        if (
            config.timeframe.interval_start(config.start) != config.start
            or config.timeframe.interval_start(config.end) != config.end
        ):
            raise BacktestRequestInvalid("unaligned_range")
        _warmup_start(config)
        current_minute = config.timeframe.interval_start(now)
        if config.end >= current_minute:
            raise BacktestRequestInvalid("end_not_finalizable")
        intervals = (config.end - config.start) // config.timeframe.duration
        if intervals > self._max_intervals:
            raise BacktestRequestInvalid("range_too_large")

    async def _execute(self, request: BacktestJobRequest) -> None:
        job_id = request.job_id
        config = request.config
        try:
            await self._store.mark_running(job_id, self.utc_now())
            warmup_start = _warmup_start(config)
            candles = tuple(await self._store.list_candles(config, warmup_start, config.end))
            self._validate_candles(config, warmup_start, candles)
            report = await asyncio.to_thread(self._runner, config, candles)
            if not isinstance(report, BacktestPerformanceReport):
                raise BacktestReportError("The backtest runner returned no report model.")
            report = validate_performance_report_json(report.model_dump_json())
            await self._store.finish(
                job_id,
                status=BacktestJobStatus.SUCCEEDED,
                error_code=None,
                report=report,
                finished_at=self.utc_now(),
            )
        except _CandleSeriesInvalid as error:
            await self._finish_failed(job_id, error.code)
        except BacktestInputError:
            await self._finish_failed(job_id, "invalid_backtest_input")
        except BacktestRunError:
            await self._finish_failed(job_id, "simulation_failed")
        except BacktestReportError:
            await self._finish_failed(job_id, "report_failed")
        except ValidationError:
            await self._finish_failed(job_id, "report_failed")
        except BacktestStoreUnavailable:
            await self._finish_failed(job_id, "store_unavailable")
        except asyncio.CancelledError:
            await self._finish_failed(job_id, "interrupted")
            raise
        except Exception as error:
            logger.error(
                "Backtest job failed",
                extra={
                    "event": "backtest.job_failed",
                    "job_id": str(job_id),
                    "error_type": type(error).__name__,
                },
            )
            await self._finish_failed(job_id, "internal_error")
        finally:
            async with self._lock:
                if self._active_job_id == job_id:
                    self._active_job_id = None
                    self._task = None

    async def _finish_failed(self, job_id: UUID, error_code: str) -> None:
        try:
            await self._store.finish(
                job_id,
                status=BacktestJobStatus.FAILED,
                error_code=error_code,
                report=None,
                finished_at=self.utc_now(),
            )
        except BacktestStoreUnavailable as error:
            logger.error(
                "Backtest job status could not be persisted",
                extra={
                    "event": "backtest.job_status_unavailable",
                    "job_id": str(job_id),
                    "error_type": type(error).__name__,
                },
            )

    @staticmethod
    def _validate_candles(
        config: BacktestConfig,
        expected_start: datetime,
        candles: Sequence[OHLCVCandle],
    ) -> None:
        if not candles:
            raise _CandleSeriesInvalid("no_candles")
        expected_count = (config.end - expected_start) // config.timeframe.duration
        if len(candles) != expected_count:
            raise _CandleSeriesInvalid("incomplete_candle_series")
        expected_open = expected_start
        for candle in candles:
            if (
                not candle.is_final
                or candle.instrument_id != config.instrument_id
                or candle.source != config.source
                or candle.timeframe is not config.timeframe
                or candle.open_time != expected_open
                or candle.close_time != expected_open + config.timeframe.duration
                or candle.volume <= 0
            ):
                raise _CandleSeriesInvalid("incomplete_candle_series")
            expected_open = candle.close_time
        if expected_open != config.end:
            raise _CandleSeriesInvalid("incomplete_candle_series")
