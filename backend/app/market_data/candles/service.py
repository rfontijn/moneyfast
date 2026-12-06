"""Runs the candle aggregator on the market-data bus and persists finalized candles."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from app.market_data.bus import MarketDataEventBus, MarketDataSubscription
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.events import CandleEvent, CandleEventBus, CandleFinalized
from app.market_data.candles.status import CandleAggregationStatus
from app.market_data.candles.writer import CandleWriter
from app.market_data.events import MarketDataEvent, TradeReceived, TradeStreamStatusChanged

logger = logging.getLogger(__name__)

# Upper bound on how long the loop sleeps without re-checking deadlines.
_MAX_WAIT = timedelta(seconds=1)
_QUEUE_SIZE = 50_000
# While running, liveness is recorded this often; a gap longer than the stall
# threshold means nothing was observed (suspended host, blocked event loop).
_HEARTBEAT = timedelta(seconds=0.5)
_STALL_THRESHOLD = timedelta(seconds=3)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CandleAggregationService:
    """Consumes ``TradeReceived`` and ``TradeStreamStatusChanged`` events.

    Candle events are published on ``events`` (a separate bus), finalized
    candles are handed to the writer. Time only advances to the clock when the
    input queue is empty, so trades still waiting in the queue are never
    treated as late.

    A wall-clock jump is not evidence that intervals were observed: when the
    process was not running for longer than ``stall_threshold`` (detected via
    ``mark_alive``), coverage of every series restarts after the stall, so the
    intervals it overlaps become ``incomplete`` instead of being finalized.
    """

    def __init__(
        self,
        bus: MarketDataEventBus,
        aggregator: CandleAggregator,
        writer: CandleWriter,
        *,
        events: CandleEventBus | None = None,
        clock: Callable[[], datetime] = _utc_now,
        queue_size: int = _QUEUE_SIZE,
        stall_threshold: timedelta = _STALL_THRESHOLD,
    ) -> None:
        if stall_threshold <= _HEARTBEAT:
            raise ValueError("stall_threshold must be longer than the heartbeat interval")
        self._bus = bus
        self.aggregator = aggregator
        self.writer = writer
        self.events = events or CandleEventBus()
        self._clock = clock
        self._queue_size = queue_size
        self._stall_threshold = stall_threshold
        self._subscription: MarketDataSubscription | None = None
        self._dropped_seen = 0
        self._task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._paused_at: datetime | None = None
        # None until liveness tracking starts (``start`` or the first ``mark_alive``).
        self._alive: datetime | None = None
        self._pending_stall: tuple[datetime, datetime] | None = None
        self._stalls = 0
        self._last_stall_at: datetime | None = None

    def subscribe(self) -> None:
        """Start receiving input events; ``start`` also runs the processing loop."""
        if self._subscription is None:
            self._subscription = self._bus.subscribe("candle_aggregation", self._queue_size)

    async def start(self) -> None:
        self.subscribe()
        self._dropped_seen = 0
        now = self._clock()
        if self._paused_at is not None:
            self._handle(self.aggregator.on_observation_gap(self._paused_at, now))
            self._paused_at = None
            self._alive = now
        else:
            self.mark_alive()
        if self._heartbeat_task is None:
            self._heartbeat_task = asyncio.create_task(self._heartbeat(), name="candle-heartbeat")
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="candle-aggregation")
        logger.info(
            "Candle aggregation started",
            extra={
                "event": "candles.started",
                "reason": ",".join(tf.value for tf in self.aggregator.timeframes),
            },
        )

    async def stop(self) -> None:
        """Gracefully drain input, finalize only covered due intervals, and flush."""
        await self._stop(finalize_due=True)

    async def pause(self) -> None:
        """Stop observation and mark a gap that is completed when aggregation resumes."""
        await self._stop(finalize_due=False)

    async def _stop(self, *, finalize_due: bool) -> None:
        already_paused = (
            self._task is None
            and self._heartbeat_task is None
            and self._subscription is None
            and self._paused_at is not None
        )
        for task in (self._task, self._heartbeat_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = self._heartbeat_task = None
        try:
            self._check_alive()
            self.process_available()
            self._resolve_stall()
            now = self._clock()
            if finalize_due:
                self._handle(self.aggregator.advance(now))
                self._paused_at = None
            elif not already_paused:
                self._handle(self.aggregator.on_observation_gap(now, now))
                self._paused_at = now
                self._alive = now
            await self.writer.flush(now, force=True)
        finally:
            if self._subscription is not None:
                self._bus.unsubscribe(self._subscription)
                self._subscription = None
        if self.writer.pending:
            logger.error(
                "Finalized candles could not be persisted before shutdown",
                extra={"event": "candles.unflushed_on_shutdown", "count": self.writer.pending},
            )
        logger.info(
            "Candle aggregation stopped",
            extra={"event": "candles.stopped", "count": self.writer.persisted},
        )

    def process_available(self) -> int:
        """Apply every queued input event without waiting; returns how many were applied."""
        subscription = self._subscription
        if subscription is None:
            return 0
        processed = 0
        while subscription.qsize():
            self._apply(subscription.get_nowait())
            processed += 1
        # Dropped events were published after everything still queued.
        self._check_dropped(subscription)
        return processed

    async def tick(self) -> None:
        """Drain input, advance to the clock and write whatever is due."""
        self._check_alive()
        self.process_available()
        self._resolve_stall()
        self._handle(self.aggregator.advance(self._clock()))
        await self.writer.flush(self._clock())

    def mark_alive(self) -> None:
        """Record that the process is running now; called by the heartbeat while started.

        The first call enables stall detection. If more than ``stall_threshold``
        passed since the previous call, nothing was observed in between.
        """
        now = self._clock()
        previous = self._alive
        if previous is None:
            self._alive = now
            return
        if now - previous > self._stall_threshold:
            start, _ = self._pending_stall or (previous, now)
            self._pending_stall = (start, now)
            self._stalls += 1
            self._last_stall_at = now
            logger.warning(
                "Candle aggregation was not running; overlapping intervals become incomplete",
                extra={
                    "event": "candles.observation_stalled",
                    "seconds": round((now - previous).total_seconds(), 3),
                },
            )
        self._alive = max(previous, now)

    def status(self) -> CandleAggregationStatus:
        subscription = self._subscription
        pending = subscription.qsize() if subscription is not None else None
        unhandled_drops = (
            subscription.dropped - self._dropped_seen
            if subscription is not None and subscription.dropped >= self._dropped_seen
            else None
        )
        return CandleAggregationStatus(
            timeframes=self.aggregator.timeframes,
            allowed_lateness_seconds=self.aggregator.allowed_lateness.total_seconds(),
            dropped_input_events=self._dropped_seen,
            observation_stalls=self._stalls,
            last_observation_stall_at=self._last_stall_at,
            series=self.aggregator.status(),
            persistence=self.writer.status(),
            pending_input_events=pending,
            unhandled_dropped_input_events=unhandled_drops,
        )

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(_HEARTBEAT.total_seconds())
            self.mark_alive()

    def _check_alive(self) -> None:
        if self._alive is not None:
            self.mark_alive()

    def _resolve_stall(self) -> None:
        """Apply a detected stall once everything observed before it has been applied."""
        stall, self._pending_stall = self._pending_stall, None
        if stall is not None:
            self._handle(self.aggregator.on_observation_gap(*stall))

    async def _run(self) -> None:
        subscription = self._subscription
        assert subscription is not None
        while True:
            try:
                event = await self._next_event(subscription)
                if event is not None:
                    self._apply(event)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Candle aggregation step failed",
                    extra={"event": "candles.step_failed", "error_type": type(exc).__name__},
                    exc_info=True,
                )
                await asyncio.sleep(_MAX_WAIT.total_seconds())

    async def _next_event(self, subscription: MarketDataSubscription) -> MarketDataEvent | None:
        now = self._clock()
        wake = now + _MAX_WAIT
        for deadline in (self.aggregator.next_deadline(), self.writer.next_flush_at()):
            if deadline is not None:
                wake = min(wake, deadline)
        timeout = max((wake - now).total_seconds(), 0)
        try:
            async with asyncio.timeout(timeout):
                return await subscription.get()
        except TimeoutError:
            return None

    def _check_dropped(self, subscription: MarketDataSubscription) -> None:
        if subscription.dropped > self._dropped_seen:
            self._handle(self.aggregator.on_input_dropped(self._clock()))
            self._dropped_seen = subscription.dropped

    def _apply(self, event: MarketDataEvent) -> None:
        self._check_alive()
        if self._pending_stall is not None:
            observed_at = (
                event.at if isinstance(event, TradeStreamStatusChanged) else event.received_at
            )
            if observed_at > self._pending_stall[0]:
                self._resolve_stall()
        if isinstance(event, TradeReceived):
            self._handle(self.aggregator.on_trade(event.trade, event.received_at))
        elif isinstance(event, TradeStreamStatusChanged):
            self._handle(self.aggregator.on_stream_status(event))

    def _handle(self, events: list[CandleEvent]) -> None:
        now = self._clock()
        for event in events:
            if isinstance(event, CandleFinalized):
                self.writer.enqueue(event.candle, now)
            self.events.publish(event)
