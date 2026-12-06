"""Background recorder that stores signals of each new scan exactly once."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.infrastructure.persistence.signal_repository import SignalRepository
from app.scanner.models import ScannerResults
from app.scanner.runtime import ScannerRuntime
from app.signals.engine import SignalEngine
from app.signals.latest import LatestSignalStatus, build_latest_signals
from app.signals.models import Signal
from app.strategies import EmaTrendRsiStrategy
from app.strategies.base import Strategy

logger = logging.getLogger(__name__)


class SignalRecorder:
    """Polls the scanner and stores the signals of every new scan in one transaction.

    The scan identity comes only from ``scanner.results()``. Each ``scan_id`` is attempted
    once, also after a failure; nothing is retried or backfilled. Only items with status
    ``signal`` are stored. Process-local: run one recorder per deployment.
    """

    def __init__(
        self,
        scanner: ScannerRuntime,
        session_factory: async_sessionmaker[AsyncSession],
        strategy: Strategy,
        engine: SignalEngine,
        *,
        enabled: bool,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll interval must be positive")
        self.enabled = enabled
        self._scanner = scanner
        self._session_factory = session_factory
        self._strategy = strategy
        self._engine = engine
        self._poll_interval_seconds = poll_interval_seconds
        self._sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_scan_id: UUID | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not self.enabled or self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(self._stop_event), name="signal-recorder")
        logger.info("Signal recorder started", extra={"event": "signals.recorder_started"})

    async def stop(self) -> None:
        """Finish an in-flight poll before stopping; idempotent and safe to restart."""
        task, self._task = self._task, None
        if task is None:
            return
        stop_event, self._stop_event = self._stop_event, None
        if stop_event is not None:
            stop_event.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(
                "Signal recorder task had failed",
                extra={"event": "signals.recorder_failed", "error_type": type(exc).__name__},
            )
        logger.info("Signal recorder stopped", extra={"event": "signals.recorder_stopped"})

    async def _run(self, stop_event: asyncio.Event | None = None) -> None:
        stop_event = stop_event or asyncio.Event()
        while not stop_event.is_set():
            await self.poll_once()
            sleeper = asyncio.create_task(self._sleep(self._poll_interval_seconds))
            stopping = asyncio.create_task(stop_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (sleeper, stopping), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                children = (sleeper, stopping)
                for task in children:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*children, return_exceptions=True)
            if sleeper in done:
                await sleeper
            if stopping in done:
                return

    async def poll_once(self) -> bool:
        """Process the latest scan if it is new; return whether a scan was attempted.

        Never raises except for cancellation: every other failure is logged and the next
        poll continues.
        """
        try:
            results = self._new_results()
            if results is None:
                return False
            # Marked before the attempt, so a failing scan is never retried.
            self._last_scan_id = results.run.scan_id
            await self._persist(results)
            return True
        except Exception as exc:
            logger.error(
                "Signal poll failed",
                extra={"event": "signals.poll_failed", "error_type": type(exc).__name__},
            )
            return False

    def _new_results(self) -> ScannerResults | None:
        # Cheap pre-check; the scan identity itself is taken from the results.
        if self._scanner.status().last_scan_id in (None, self._last_scan_id):
            return None
        results = self._scanner.results()
        if results is None or results.run.scan_id == self._last_scan_id:
            return None
        return results

    async def _persist(self, results: ScannerResults) -> None:
        scan_id = results.run.scan_id
        try:
            signals = self._current_signals(results)
            if not signals:
                return
            async with self._session_factory() as session, session.begin():
                result = await SignalRepository(session).add_signals(signals, scan_id)
        except Exception as exc:
            logger.error(
                "Signal persistence failed",
                extra={
                    "event": "signals.persist_failed",
                    "scan_id": str(scan_id),
                    "error_type": type(exc).__name__,
                },
            )
            return
        logger.info(
            "Signals persisted",
            extra={
                "event": "signals.persisted",
                "scan_id": str(scan_id),
                "inserted": result.inserted,
                "duplicates": result.duplicates,
                "rejected": result.rejected,
            },
        )

    def _current_signals(self, results: ScannerResults) -> list[Signal]:
        latest = build_latest_signals(results, self._strategy, self._engine)
        return [
            item.signal
            for item in latest.items
            if item.status is LatestSignalStatus.SIGNAL and item.signal is not None
        ]


def create_signal_recorder(
    settings: Settings,
    scanner: ScannerRuntime,
    session_factory: async_sessionmaker[AsyncSession],
) -> SignalRecorder:
    return SignalRecorder(
        scanner,
        session_factory,
        EmaTrendRsiStrategy(),
        SignalEngine(),
        enabled=settings.signal_persistence_enabled,
    )
