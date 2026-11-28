"""One process-local scheduler and the latest complete scan."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.market_data.service import MarketDataService
from app.scanner.assessment import candle_age_reasons, expected_interval, feed_changed, observe_feed
from app.scanner.models import (
    ScannerResults,
    ScannerState,
    ScannerStatus,
    ScanOutcome,
    ScanReason,
    ScanRun,
    ScanRunOutcome,
    ScanTarget,
    TargetValidity,
)
from app.scanner.service import ScannerRunCancelled, ScannerService
from app.scanner.settings import (
    MAX_CANDLE_AGE_SECONDS,
    RESULT_MAX_AGE_SECONDS,
    SCAN_DEADLINE_SECONDS,
    SCAN_INTERVAL_SECONDS,
    SETTLEMENT_BUFFER_SECONDS,
)

logger = logging.getLogger(__name__)
_CLOCK_RECHECK_SECONDS = 1.0


def _next_tick(now: datetime, interval: timedelta, settlement: timedelta) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    elapsed = now - settlement - epoch
    return epoch + interval * (elapsed // interval + 1) + settlement


class ScannerRuntime:
    def __init__(
        self,
        enabled: bool,
        service: ScannerService,
        *,
        interval_seconds: int = SCAN_INTERVAL_SECONDS,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("scanner interval must be positive")
        if enabled and service.settlement_delay + timedelta(
            seconds=SCAN_INTERVAL_SECONDS
        ) > timedelta(seconds=MAX_CANDLE_AGE_SECONDS):
            raise ValueError("scanner settlement and candle age may not exceed 120 seconds")
        self.enabled = enabled
        self._service = service
        self._interval_seconds = interval_seconds
        self._state = ScannerState.IDLE if enabled else ScannerState.DISABLED
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._last_run: ScanRun | None = None
        self._last_error: str | None = None
        self._next_run_at: datetime | None = None
        self._last_started_at: datetime | None = None
        self._last_finished_at: datetime | None = None
        self._runs = 0
        self._skipped_ticks = 0

    async def start(self) -> None:
        if not self.enabled or (self._task is not None and not self._task.done()):
            return
        self._state = ScannerState.IDLE
        self._next_run_at = self._service.now()
        self._task = asyncio.create_task(self._run(), name="market-scanner")
        logger.info("Market scanner started", extra={"event": "scanner.scheduler_started"})

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._next_run_at = None
        self._state = ScannerState.STOPPED if self.enabled else ScannerState.DISABLED
        if self.enabled and task is not None:
            logger.info("Market scanner stopped", extra={"event": "scanner.scheduler_stopped"})

    def status(self) -> ScannerStatus:
        run = self._last_run
        next_run_at = self._next_run_at
        if next_run_at is not None and next_run_at <= self._service.now():
            next_run_at = None
        return ScannerStatus(
            enabled=self.enabled,
            state=self._state,
            interval_seconds=self._interval_seconds,
            deadline_seconds=SCAN_DEADLINE_SECONDS,
            settlement_delay_seconds=self._service.settlement_delay.total_seconds(),
            target_count=len(self._service.targets),
            next_run_at=next_run_at,
            last_started_at=self._last_started_at,
            last_finished_at=self._last_finished_at,
            last_scan_id=run.scan_id if run is not None else None,
            last_outcome=run.outcome if run is not None else None,
            last_duration_ms=run.duration_ms if run is not None else None,
            last_error=self._last_error,
            runs=self._runs,
            skipped_ticks=self._skipped_ticks,
        )

    def results(self) -> ScannerResults | None:
        run = self._last_run
        if run is None:
            return None
        feed = self._service.market_snapshot()
        now = self._service.now()
        age_seconds = (now - run.as_of).total_seconds()
        validity: list[TargetValidity] = []
        current_ready: list[ScanTarget] = []
        for result in run.results:
            reasons: list[ScanReason] = []
            if age_seconds < 0:
                reasons.append(ScanReason.RESULT_FROM_FUTURE)
            elif age_seconds > RESULT_MAX_AGE_SECONDS:
                reasons.append(ScanReason.RESULT_TOO_OLD)
            _, expected_close = expected_interval(
                now, result.target.timeframe, self._service.settlement_delay
            )
            if result.expected_close_time != expected_close:
                reasons.append(ScanReason.TARGET_INTERVAL_CHANGED)
            if result.outcome is not ScanOutcome.READY:
                reasons.append(ScanReason.RESULT_NOT_READY)
            if run.outcome in (ScanRunOutcome.FAILED, ScanRunOutcome.CANCELLED):
                reasons.append(ScanReason.RUN_NOT_COMPLETED)
            if result.candle is not None:
                reasons.extend(candle_age_reasons(result.candle.close_time, now))
            if result.provider_market is not None:
                observation, feed_reasons, _ = observe_feed(
                    result.target,
                    result.provider_market,
                    result.expected_open_time,
                    result.expected_close_time,
                    feed,
                )
                reasons.extend(feed_reasons)
                reasons.extend(self._service.integrity_reasons(result, observation))
                if result.feed_after is not None and feed_changed(result.feed_after, observation):
                    reasons.append(ScanReason.FEED_CHANGED_SINCE_SCAN)
                if result.candle is not None and observation.expected_gap is not None:
                    reasons.append(ScanReason.CANDLE_GAP_CONFLICT)
            elif ScanReason.RESULT_NOT_READY not in reasons:
                reasons.append(ScanReason.RESULT_NOT_READY)
            combined = tuple(dict.fromkeys(reasons))
            is_current = not combined
            validity.append(
                TargetValidity(target=result.target, is_current=is_current, reasons=combined)
            )
            if is_current:
                current_ready.append(result.target)
        return ScannerResults(
            run=run,
            checked_at=now,
            age_seconds=age_seconds,
            max_age_seconds=RESULT_MAX_AGE_SECONDS,
            validity=tuple(validity),
            current_ready_targets=tuple(current_ready),
        )

    async def _run(self) -> None:
        interval = timedelta(seconds=self._interval_seconds)
        due = _next_tick(self._service.now(), interval, self._service.settlement_delay)
        self._next_run_at = due
        await self._run_once()
        while True:
            now = self._service.now()
            if now >= due:
                missed = (now - due) // interval + 1
                self._skip_ticks(missed - 1)
                due += interval * missed
                self._next_run_at = due
                await self._run_once()
                now = self._service.now()
                if now >= due:
                    missed = (now - due) // interval + 1
                    self._skip_ticks(missed)
                    due += interval * missed
                self._next_run_at = due

            delay = max(0, (due - self._service.now()).total_seconds())
            await asyncio.sleep(min(delay, _CLOCK_RECHECK_SECONDS))
            now = self._service.now()
            if now < due:
                continue
            skipped = (now - due) // interval
            self._skip_ticks(skipped)
            due += interval * (skipped + 1)
            self._next_run_at = due
            await self._run_once()

    def _skip_ticks(self, count: int) -> None:
        if count:
            self._skipped_ticks += count
            logger.warning(
                "Skipped scanner ticks after an overrun",
                extra={"event": "scanner.ticks_skipped", "count": count},
            )

    async def _run_once(self) -> None:
        if self._lock.locked():
            self._skipped_ticks += 1
            logger.warning(
                "Skipped overlapping market scan",
                extra={"event": "scanner.overlap_skipped"},
            )
            return
        async with self._lock:
            self._state = ScannerState.RUNNING
            self._last_started_at = self._service.now()
            self._last_error = None
            try:
                run = await self._service.scan()
            except ScannerRunCancelled as exc:
                self._record(exc.run)
                raise
            except asyncio.CancelledError:
                self._last_run = None
                self._last_error = ScanReason.SCAN_CANCELLED.value
                raise
            except Exception as exc:
                self._last_run = None
                self._last_error = type(exc).__name__
                self._last_finished_at = self._service.now()
                self._runs += 1
                logger.error(
                    "Scanner runtime failed to complete a run",
                    extra={"event": "scanner.runtime_failed", "error_type": type(exc).__name__},
                )
            else:
                self._record(run)
            finally:
                self._state = ScannerState.IDLE

    def _record(self, run: ScanRun) -> None:
        self._last_run = run
        self._last_started_at = run.started_at
        self._last_finished_at = run.finished_at
        self._last_error = (
            run.reasons[0].value if run.reasons else "target_error" if run.error_count else None
        )
        self._runs += 1


def create_scanner(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    market_data: MarketDataService,
) -> ScannerRuntime:
    settlement = timedelta(
        seconds=(
            settings.candle_allowed_lateness_seconds
            + settings.candle_flush_interval_seconds
            + SETTLEMENT_BUFFER_SECONDS
        )
    )
    service = ScannerService(
        session_factory,
        market_data,
        settings.market_scanner_targets,
        settings.market_scanner_timeframes,
        settlement,
    )
    return ScannerRuntime(settings.market_scanner_enabled, service)


def get_scanner(request: Request) -> ScannerRuntime:
    scanner = getattr(request.app.state, "scanner", None)
    if not isinstance(scanner, ScannerRuntime):
        raise RuntimeError("Scanner resources have not been initialized")
    return scanner
