"""Coalesce account-stream signals into bounded read-only C1 reconciliation cycles."""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from enum import StrEnum

from app.live_trading.reconciliation import (
    ReconciliationOutcome,
    ReconciliationReport,
)

DEFAULT_MIN_INTERVAL = 0.5
DEFAULT_RATE_LIMIT_COOLDOWN = 60.0
MAX_INTERVAL_SECONDS = 300.0
logger = logging.getLogger(__name__)


class ReconciliationTriggerReason(StrEnum):
    SUBSCRIBED = "subscribed"
    RESUBSCRIBED = "resubscribed"
    ACCOUNT_EVENT = "account_event"
    # The live worker's periodic REST check, independent of the account stream (TASK-025E2).
    POLL = "poll"
    # An order was just sent, or its sending ended in an unknown outcome (TASK-025E2).
    SUBMISSION = "submission"
    # A C2 history scan found orders that Get order must link or confirm (TASK-025E2).
    HISTORY = "history"


class ReconciliationTrigger:
    """Run at most one C1 cycle at a time and merge concurrent requests into one follow-up."""

    def __init__(
        self,
        cycle: Callable[[], Awaitable[ReconciliationReport]],
        clock: Callable[[], datetime],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        rate_limit_cooldown: float = DEFAULT_RATE_LIMIT_COOLDOWN,
        on_report: Callable[[ReconciliationReport], None] | None = None,
    ) -> None:
        self._check_duration("min_interval", min_interval, allow_zero=True)
        self._check_duration("rate_limit_cooldown", rate_limit_cooldown, allow_zero=False)
        self._cycle = cycle
        self._clock = clock
        self._sleep = sleep
        self._min_interval = min_interval
        self._rate_limit_cooldown = rate_limit_cooldown
        self._on_report = on_report
        self._pending = False
        self._pending_reasons: set[ReconciliationTriggerReason] = set()
        self._last_started: datetime | None = None
        self._cooldown_until: datetime | None = None
        self._last_report: ReconciliationReport | None = None
        self._worker: asyncio.Task[None] | None = None
        self._stopped = False

    @staticmethod
    def _check_duration(name: str, value: float, *, allow_zero: bool) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            or (not allow_zero and value == 0)
            or value > MAX_INTERVAL_SECONDS
        ):
            lower = "0" if allow_zero else "> 0"
            raise ValueError(f"{name} must be {lower} and at most {MAX_INTERVAL_SECONDS}")

    def __repr__(self) -> str:
        return (
            "ReconciliationTrigger("
            f"min_interval={self._min_interval}, "
            f"rate_limit_cooldown={self._rate_limit_cooldown})"
        )

    @property
    def last_report(self) -> ReconciliationReport | None:
        """Return the original immutable C1 report from the most recent completed cycle."""
        return self._last_report

    @property
    def pending_reasons(self) -> frozenset[ReconciliationTriggerReason]:
        return frozenset(self._pending_reasons)

    def request(self, reason: ReconciliationTriggerReason) -> None:
        """Queue a trigger without waiting for REST; duplicate requests are coalesced."""
        if not isinstance(reason, ReconciliationTriggerReason):
            raise ValueError("unsupported reconciliation trigger reason")
        if self._stopped:
            return
        self._pending = True
        self._pending_reasons.add(reason)
        if self._worker is None or self._worker.done():
            self._schedule_worker()

    def _schedule_worker(self) -> None:
        self._worker = asyncio.create_task(self._drain())
        self._worker.add_done_callback(self._worker_done)

    def _worker_done(self, task: asyncio.Task[None]) -> None:
        if self._worker is task:
            self._worker = None
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error(
                    "C1 reconciliation trigger worker failed",
                    extra={"error_type": type(error).__name__},
                )
        if self._pending and not self._stopped and self._worker is None:
            self._schedule_worker()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("reconciliation trigger clock must return UTC-aware datetimes")
        return now

    def _delay_until_start(self, now: datetime) -> float:
        deadlines: list[datetime] = []
        if self._last_started is not None:
            deadlines.append(self._last_started + timedelta(seconds=self._min_interval))
        if self._cooldown_until is not None:
            deadlines.append(self._cooldown_until)
        if not deadlines:
            return 0
        return max(0.0, (max(deadlines) - now).total_seconds())

    async def _drain(self) -> None:
        while self._pending and not self._stopped:
            delay = self._delay_until_start(self._now())
            if delay:
                await self._sleep(delay)
                if self._stopped:
                    return
            # Requests during the wait are satisfied by the imminent cycle.
            self._pending = False
            self._pending_reasons.clear()
            started_at = self._now()
            self._last_started = started_at
            report = await self._cycle()
            self._last_report = report
            if any(
                result.outcome == ReconciliationOutcome.RATE_LIMITED for result in report.results
            ):
                self._cooldown_until = self._now() + timedelta(seconds=self._rate_limit_cooldown)
            if self._on_report is not None:
                self._on_report(report)

    async def stop(self) -> None:
        """Cancel the active cycle or wait and discard all queued triggers."""
        self._stopped = True
        self._pending = False
        self._pending_reasons.clear()
        worker = self._worker
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                if not worker.cancelled():
                    raise
        self._worker = None
