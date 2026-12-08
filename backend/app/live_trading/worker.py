"""Live background worker (TASK-025E2): recovery, reconciliation and the single stop.

The worker runs whenever the live API is enabled, independent of the trading state. The
emergency stop only blocks new entries; protection of an existing position continues.

- Startup: every order left in ``submitting`` becomes unknown before anything else (B-08).
- One ``ReconciliationTrigger`` runs at most one Get order (C1) cycle at a time. The account
  stream (C3), a fixed poll, every submission and C2 history scans only request a cycle.
- After each C1 cycle a protection pass asks the execution service to place the single stop
  for every open position that never had one (B-14). The execution service decides whether
  that is allowed now; the worker never retries an order, sells or cancels.
- C2 scans the order list and trade history periodically, as best-effort discovery (B-10).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import datetime, timedelta
from typing import Any, Final, Protocol
from uuid import UUID

from pydantic import TypeAdapter

from app.domain.market.values import UtcDatetime
from app.live_trading.execution import (
    LiveExecutionError,
    LiveSubmissionClosedError,
    ReconciliationCycle,
    Submission,
    SubmissionOutcome,
)
from app.live_trading.history_reconciliation import HistoryScanReport
from app.live_trading.reconciliation import ReconciliationReport
from app.live_trading.reconciliation_trigger import (
    ReconciliationTrigger,
    ReconciliationTriggerReason,
)
from app.live_trading.service import LiveLedgerError

_UTC: TypeAdapter[datetime] = TypeAdapter(UtcDatetime)
logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS: Final = 10.0
HISTORY_INTERVAL_SECONDS: Final = 900.0
# C2 looks back one trade window; older history is not rescanned automatically.
HISTORY_LOOKBACK: Final = timedelta(hours=24)


class ProtectionExecution(Protocol):
    """The execution operations the worker uses; ``LiveExecutionService`` has them."""

    def require_open(self) -> None: ...

    async def recover(self) -> list[UUID]: ...

    async def protect_entry(self, entry_id: UUID) -> Submission: ...


class ProtectionLedger(Protocol):
    async def entries_needing_protection(self) -> list[UUID]: ...


class HistoryScan(Protocol):
    async def scan(
        self, markets: Sequence[str], *, start: datetime, end: datetime
    ) -> HistoryScanReport: ...


class AccountStream(Protocol):
    async def run(self) -> None: ...

    async def stop(self) -> None: ...


class Requester(Protocol):
    def request(self, reason: ReconciliationTriggerReason) -> None: ...


class LiveWorker:
    def __init__(
        self,
        *,
        execution: ProtectionExecution,
        ledger: ProtectionLedger,
        reconciler: ReconciliationCycle,
        clock: Callable[[], datetime],
        markets: Sequence[str],
        history: HistoryScan | None = None,
        account_stream: Callable[[Requester], AccountStream] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        history_interval: float = HISTORY_INTERVAL_SECONDS,
    ) -> None:
        if not poll_interval > 0 or not history_interval > 0:
            raise ValueError("worker intervals must be positive")
        self._execution = execution
        self._ledger = ledger
        self._reconciler = reconciler
        self._clock = clock
        self._markets = tuple(markets)
        self._history = history
        self._account_stream_factory = account_stream
        self._sleep = sleep
        self._poll_interval = poll_interval
        self._history_interval = history_interval
        self._trigger: ReconciliationTrigger | None = None
        self._stream: AccountStream | None = None
        self._tasks: list[asyncio.Task[None]] = []
        # Entries that cannot be protected need manual review; alarm once per process.
        self._alarmed: set[UUID] = set()

    def _now(self) -> datetime:
        return _UTC.validate_python(self._clock(), strict=True)

    async def start(self) -> list[UUID]:
        """Recover, then start reconciliation. Returns the orders recovery made unknown."""
        if self._trigger is not None:
            raise RuntimeError("the live worker is already running")
        recovered = await self._execution.recover()
        if recovered:
            logger.error(
                "LIVE ALARM: orders left submitting are now unknown; manual review required",
                extra={"order_ids": ",".join(str(order_id) for order_id in recovered)},
            )
        self._trigger = ReconciliationTrigger(self.run_cycle, self._clock, sleep=self._sleep)
        self._spawn(self._poll())
        if self._history is not None:
            self._spawn(self._scan_history())
        if self._account_stream_factory is not None:
            self._stream = self._account_stream_factory(self._trigger)
            self._spawn(self._run_stream(self._stream))
        return recovered

    async def stop(self) -> None:
        if self._stream is not None:
            with contextlib.suppress(Exception):
                await self._stream.stop()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        if self._trigger is not None:
            await self._trigger.stop()
        self._trigger = None
        self._stream = None

    def notify_submission(self) -> None:
        """Request a reconciliation cycle soon after an order was sent or became unknown."""
        if self._trigger is not None:
            self._trigger.request(ReconciliationTriggerReason.SUBMISSION)

    async def run_cycle(self) -> ReconciliationReport:
        """One C1 cycle, then one protection pass. Never runs concurrently via the trigger."""
        try:
            report = await self._reconciler.run_cycle()
        except Exception:
            # Protection must not depend on a successful cycle of other orders. Cancellation
            # (shutdown) is not caught: then no protection pass starts.
            logger.exception("live reconciliation cycle failed")
            report = ReconciliationReport(results=())
        await self.protect_pending()
        return report

    async def protect_pending(self) -> None:
        """Ask for the single stop of every open position that never had one."""
        try:
            self._execution.require_open()
        except LiveSubmissionClosedError:
            # Nothing was ever sent while the gate is closed, so nothing needs protection.
            return
        for entry_id in await self._ledger.entries_needing_protection():
            if entry_id in self._alarmed:
                continue
            try:
                submission = await self._execution.protect_entry(entry_id)
            except (LiveExecutionError, LiveLedgerError) as error:
                logger.warning(
                    "live protection refused: %s",
                    error,
                    extra={"event": "live.protection_refused", "entry_id": str(entry_id)},
                )
                continue
            if submission.outcome == SubmissionOutcome.NOT_PROTECTABLE:
                # The execution service already raised the alarm; never try again here.
                self._alarmed.add(entry_id)
            elif submission.outcome != SubmissionOutcome.NOT_READY:
                # Submitted, rejected or unknown: let Get order confirm what happened.
                self.notify_submission()

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        self._tasks.append(asyncio.create_task(coroutine))

    async def _poll(self) -> None:
        while True:
            if self._trigger is not None:
                self._trigger.request(ReconciliationTriggerReason.POLL)
            await self._sleep(self._poll_interval)

    async def _scan_history(self) -> None:
        assert self._history is not None
        while True:
            end = self._now().replace(microsecond=0)
            try:
                report = await self._history.scan(
                    self._markets, start=end - HISTORY_LOOKBACK, end=end
                )
            except Exception:
                logger.exception("live history scan failed")
            else:
                if report.unknown_own_orders or report.conflicts:
                    logger.error(
                        "LIVE ALARM: history scan found unknown own orders or conflicts",
                        extra={"event": "live.history_alarm", "outcome": report.outcome.value},
                    )
                if report.unresolved_orders and self._trigger is not None:
                    self._trigger.request(ReconciliationTriggerReason.HISTORY)
            await self._sleep(self._history_interval)

    async def _run_stream(self, stream: AccountStream) -> None:
        try:
            await stream.run()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Polling continues; only the faster trigger is lost.
            logger.error(
                "LIVE ALARM: account stream stopped; reconciliation continues by polling",
                extra={"event": "live.account_stream_stopped", "error_type": type(error).__name__},
            )
