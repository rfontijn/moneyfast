"""Candle service and writer tests with an in-memory store and a manual clock."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from app.domain.market import InstrumentId, MarketTrade, OHLCVCandle, TimeFrame
from app.infrastructure.persistence.market_repository import CandleInsertResult
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.events import (
    CandleCorrectionRequired,
    CandleEvent,
    CandleFinalized,
    CandleGapDetected,
    GapReason,
)
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.writer import CandleWriter
from app.market_data.events import TradeReceived, TradeStreamState, TradeStreamStatusChanged

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-feed"
type Key = tuple[InstrumentId, TimeFrame, datetime, str]


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_candle(minute: int = 0, **overrides: Any) -> OHLCVCandle:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": TimeFrame.M1,
        "open_time": at(60 * minute),
        "close_time": at(60 * minute + 60),
        "open": Decimal("100"),
        "high": Decimal("101"),
        "low": Decimal("99"),
        "close": Decimal("100.5"),
        "volume": Decimal("2"),
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


class FakeStore:
    """First-write-wins store; ``failures`` are raised by the next calls, in order."""

    def __init__(self) -> None:
        self.rows: dict[Key, OHLCVCandle] = {}
        self.calls: list[list[OHLCVCandle]] = []
        self.failures: list[Exception] = []
        self.reject_open_times: set[datetime] = set()

    async def __call__(self, candles: Sequence[OHLCVCandle], /) -> CandleInsertResult:
        self.calls.append(list(candles))
        if self.failures:
            raise self.failures.pop(0)
        if any(c.open_time in self.reject_open_times for c in candles):
            raise IntegrityError("INSERT", {}, Exception("violates foreign key"))
        inserted = 0
        for candle in candles:
            key = (candle.instrument_id, candle.timeframe, candle.open_time, candle.source)
            if key not in self.rows:
                self.rows[key] = candle
                inserted += 1
        return CandleInsertResult(inserted=inserted, duplicates=len(candles) - inserted)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def set(self, seconds: float) -> None:
        self.now = at(seconds)


def transient() -> Exception:
    return OperationalError("INSERT", {}, Exception("connection refused"))


# -- writer -------------------------------------------------------------------------------


def make_writer(store: FakeStore, batch_size: int = 2, **kwargs: Any) -> CandleWriter:
    return CandleWriter(store, batch_size=batch_size, flush_interval=timedelta(seconds=5), **kwargs)


async def test_writer_flushes_full_batches_immediately() -> None:
    store = FakeStore()
    writer = make_writer(store)
    writer.enqueue(make_candle(0), T0)
    await writer.flush(T0)
    assert store.calls == []

    writer.enqueue(make_candle(1), T0)
    await writer.flush(T0)

    assert [len(call) for call in store.calls] == [2]
    assert (writer.pending, writer.persisted) == (0, 2)


async def test_writer_flushes_partial_batch_after_interval() -> None:
    store = FakeStore()
    writer = make_writer(store, batch_size=10)
    writer.enqueue(make_candle(0), T0)

    await writer.flush(at(4.9))
    assert store.calls == []
    assert writer.next_flush_at() == at(5)
    await writer.flush(at(5))
    assert writer.persisted == 1


async def test_writer_duplicate_writes_are_safe() -> None:
    store = FakeStore()
    writer = make_writer(store)
    first = make_candle(0)
    writer.enqueue(first, T0)
    writer.enqueue(make_candle(0, close=Decimal("100.9")), T0)
    await writer.flush(T0)

    assert (writer.persisted, writer.duplicates) == (1, 1)
    assert list(store.rows.values()) == [first]


async def test_writer_keeps_candles_and_retries_after_transient_error() -> None:
    store = FakeStore()
    store.failures = [transient(), transient()]
    writer = make_writer(store, batch_size=1)
    writer.enqueue(make_candle(0), T0)

    await writer.flush(T0)
    assert (writer.pending, writer.failed_attempts, writer.last_error) == (
        1,
        1,
        "OperationalError",
    )
    assert writer.next_flush_at() == at(1)
    await writer.flush(at(0.5))  # retry not yet due
    assert len(store.calls) == 1
    await writer.flush(at(1))
    assert writer.next_flush_at() == at(3)  # backoff doubles
    await writer.flush(at(3))

    assert (writer.pending, writer.persisted) == (0, 1)
    assert writer.status().failed_attempts == 2


async def test_writer_isolates_candles_the_database_rejects() -> None:
    store = FakeStore()
    store.reject_open_times = {at(60)}
    writer = make_writer(store, batch_size=3)
    for minute in range(3):
        writer.enqueue(make_candle(minute), T0)

    await writer.flush(T0)

    assert writer.persisted == 2
    assert writer.rejected == 1
    assert writer.pending == 0
    assert {key[2] for key in store.rows} == {T0, at(120)}


async def test_writer_rejects_candles_that_would_be_rounded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    writer = make_writer(FakeStore())

    assert not writer.enqueue(make_candle(0, is_final=False), T0)
    assert not writer.enqueue(make_candle(0, volume=Decimal("1.0000000000000000001")), T0)
    assert (writer.pending, writer.rejected) == (0, 2)
    assert "candles.persist_rejected" in {getattr(r, "event", None) for r in caplog.records}


async def test_writer_backlog_is_bounded_and_drops_are_counted() -> None:
    writer = make_writer(FakeStore(), batch_size=1, max_pending=2)
    for minute in range(3):
        writer.enqueue(make_candle(minute), T0)

    assert (writer.pending, writer.dropped) == (2, 1)


async def test_forced_flush_ignores_schedule() -> None:
    store = FakeStore()
    store.failures = [transient()]
    writer = make_writer(store, batch_size=10)
    writer.enqueue(make_candle(0), T0)
    await writer.flush(at(5))  # fails, retry scheduled at 6 s

    await writer.flush(at(5), force=True)

    assert writer.persisted == 1


# -- service ------------------------------------------------------------------------------


class Harness:
    def __init__(
        self,
        batch_size: int = 1,
        queue_size: int = 1000,
        stall_threshold: timedelta = timedelta(seconds=3),
    ) -> None:
        self.bus = MarketDataEventBus()
        self.clock = Clock()
        self.store = FakeStore()
        self.writer = CandleWriter(
            self.store, batch_size=batch_size, flush_interval=timedelta(seconds=300)
        )
        self.service = CandleAggregationService(
            self.bus,
            CandleAggregator((TimeFrame.M1, TimeFrame.M5), timedelta(seconds=5)),
            self.writer,
            clock=self.clock,
            queue_size=queue_size,
            stall_threshold=stall_threshold,
        )
        self.output = self.service.events.subscribe("test")
        self.service.subscribe()

    def stream(
        self, seconds: float, state: TradeStreamState = TradeStreamState.LIVE, reason: str = "x"
    ) -> None:
        self.bus.publish(TradeStreamStatusChanged(BTC, SOURCE, state, at(seconds), reason))

    def trade(
        self,
        trade_id: str,
        seconds: float,
        quantity: str = "1",
        price: str = "100",
        received: float | None = None,
    ) -> None:
        trade = MarketTrade(
            instrument_id=BTC,
            trade_id=trade_id,
            price=Decimal(price),
            quantity=Decimal(quantity),
            timestamp=at(seconds),
            source=SOURCE,
        )
        received_at = at(seconds + 0.1 if received is None else received)
        self.bus.publish(TradeReceived(trade=trade, received_at=received_at))

    def heartbeats(self, start: int, end: int) -> None:
        for second in range(start, end + 1):
            self.clock.set(second)
            self.service.mark_alive()

    def published(self) -> list[CandleEvent]:
        events = []
        while self.output.qsize():
            events.append(self.output.get_nowait())
        return events


async def test_trades_flow_into_persisted_candles() -> None:
    h = Harness()
    h.stream(0)
    h.trade("a", 10, "0.5", "100")
    h.trade("a", 10, "0.5", "100")  # duplicate delivery
    h.trade("b", 20, "0.25", "101")
    h.clock.set(30)
    await h.service.tick()
    assert h.store.rows == {}  # open candles are never persisted

    h.clock.set(65)
    await h.service.tick()

    ((key, candle),) = h.store.rows.items()
    assert key[1] is TimeFrame.M1
    assert candle.volume == Decimal("0.75")
    assert (candle.open, candle.close) == (Decimal("100"), Decimal("101"))
    finalized = [e for e in h.published() if isinstance(e, CandleFinalized)]
    assert [e.candle.timeframe for e in finalized] == [TimeFrame.M1]
    assert h.service.status().persistence.persisted == 1


async def test_queued_trades_are_applied_before_the_clock_advances() -> None:
    h = Harness()
    h.stream(0)
    h.trade("a", 59, price="120")  # still queued when the deadline has passed
    h.clock.set(70)

    await h.service.tick()

    (candle,) = h.store.rows.values()
    assert candle.close == Decimal("120")


async def test_candle_events_do_not_feed_back_into_the_input_bus() -> None:
    h = Harness()
    h.stream(0)
    h.trade("a", 10)
    h.clock.set(65)
    await h.service.tick()

    assert h.bus.published == 2
    assert h.published()


async def test_shutdown_flushes_pending_finalized_candles() -> None:
    h = Harness(batch_size=100)
    h.stream(0)
    h.trade("a", 10)
    h.clock.set(65)
    await h.service.tick()
    assert h.writer.pending == 1

    await h.service.stop()

    assert h.writer.pending == 0
    assert len(h.store.rows) == 1


async def test_aggregation_pause_restarts_without_finalizing_open_candles_or_leaking_tasks() -> (
    None
):
    h = Harness(batch_size=100)

    await h.service.start()
    assert len(h.bus._subscriptions) == 1
    h.stream(0)
    h.trade("open", 10)
    await h.service.pause()

    assert len(h.bus._subscriptions) == 0
    assert h.service._task is None
    assert h.service._heartbeat_task is None
    assert h.store.rows == {}
    assert h.writer.pending == 0

    await h.service.start()
    assert len(h.bus._subscriptions) == 1
    await h.service.pause()
    assert len(h.bus._subscriptions) == 0
    assert h.store.rows == {}


async def test_short_aggregation_pause_marks_missed_interval_incomplete() -> None:
    h = Harness(batch_size=100)
    await h.service.start()
    h.stream(0)
    h.trade("before-pause", 10)
    await h.service.tick()

    await h.service.pause()
    h.clock.set(11)  # shorter than the observation-stall threshold
    await h.service.start()
    h.stream(12)  # the provider resumes without an observed interruption event
    h.trade("after-pause", 13)
    await h.service.tick()

    h.clock.set(65)
    await h.service.tick()
    await h.service.stop()

    assert h.store.rows == {}
    gaps = [event for event in h.published() if isinstance(event, CandleGapDetected)]
    assert any(gap.reason is GapReason.INCOMPLETE for gap in gaps)


async def test_shutdown_decides_due_intervals_and_discards_interrupted_ones() -> None:
    h = Harness(batch_size=100)
    h.stream(0)
    h.trade("a", 10)
    h.trade("b", 70)
    h.clock.set(125)  # the first two 1m intervals are due but not yet decided
    h.stream(120, TradeStreamState.INTERRUPTED, "connection_lost")

    await h.service.stop()

    assert [k[2] for k in h.store.rows] == [T0]  # [10:01, 10:02) was interrupted in its grace
    h.stream(130)  # published after stop: ignored
    assert h.service.process_available() == 0


async def test_shutdown_reports_candles_it_could_not_persist(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = Harness(batch_size=100)
    h.store.failures = [transient()] * 3
    h.stream(0)
    h.trade("a", 10)
    h.clock.set(65)

    with caplog.at_level(logging.ERROR):
        await h.service.stop()

    assert h.writer.pending == 1
    assert h.writer.last_error == "OperationalError"
    assert "candles.unflushed_on_shutdown" in {getattr(r, "event", None) for r in caplog.records}


async def test_disconnect_produces_incomplete_gap_and_no_candle() -> None:
    h = Harness()
    h.stream(0)
    h.trade("a", 10)
    h.stream(30, TradeStreamState.INTERRUPTED, "connection_lost")
    h.clock.set(65)
    await h.service.tick()

    assert h.store.rows == {}
    gaps = [e for e in h.published() if isinstance(e, CandleGapDetected)]
    assert [(g.timeframe, g.reason, g.detail) for g in gaps] == [
        (TimeFrame.M1, GapReason.INCOMPLETE, "connection_lost")
    ]
    (series,) = h.service.status().series
    assert series.stream_state is TradeStreamState.INTERRUPTED


async def test_input_queue_overflow_breaks_coverage() -> None:
    h = Harness(queue_size=2)
    h.stream(0)
    h.trade("a", 10)
    h.trade("b", 20)  # dropped: the queue is full
    h.clock.set(30)
    await h.service.tick()
    h.clock.set(125)
    await h.service.tick()

    assert h.store.rows == {}
    assert h.service.status().dropped_input_events == 1
    gaps = [e for e in h.published() if isinstance(e, CandleGapDetected)]
    assert gaps[0].detail == "input_events_dropped"


async def test_status_reports_queued_and_unhandled_dropped_input() -> None:
    h = Harness(queue_size=1)
    h.stream(0)
    h.trade("dropped", 10)

    pending = h.service.status()
    assert pending.pending_input_events == 1
    assert pending.unhandled_dropped_input_events == 1
    assert pending.dropped_input_events == 0

    h.service.process_available()
    handled = h.service.status()
    assert handled.pending_input_events == 0
    assert handled.unhandled_dropped_input_events == 0
    assert handled.dropped_input_events == 1


async def test_failed_drop_handling_remains_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(queue_size=1)
    h.stream(0)
    h.service.process_available()
    h.trade("queued", 10)
    h.trade("dropped", 20)

    def fail_drop(at: datetime) -> list[CandleEvent]:
        raise RuntimeError("drop handling failed")

    monkeypatch.setattr(h.service.aggregator, "on_input_dropped", fail_drop)
    with pytest.raises(RuntimeError, match="drop handling failed"):
        h.service.process_available()
    status = h.service.status()
    assert status.pending_input_events == 0
    assert status.unhandled_dropped_input_events == 1
    assert status.dropped_input_events == 0


async def test_clock_jump_while_live_does_not_finalize_unobserved_intervals() -> None:
    h = Harness()
    h.service.mark_alive()  # liveness tracking as started by ``start``
    h.stream(0)
    h.trade("a", 10)
    for second in range(1, 31):  # heartbeats while running
        h.clock.set(second)
        h.service.mark_alive()
    await h.service.tick()

    h.clock.set(630)  # host suspended for 10 minutes; the stream never reported a disconnect
    h.trade("b", 629.9)  # first trade read after resuming
    await h.service.tick()
    for second in range(631, 701):
        h.clock.set(second)
        h.service.mark_alive()
    await h.service.stop()

    assert h.store.rows == {}
    gaps = [e for e in h.published() if isinstance(e, CandleGapDetected)]
    assert gaps
    assert {(g.reason, g.detail) for g in gaps} == {(GapReason.INCOMPLETE, "observation_stalled")}
    status = h.service.status()
    assert (status.observation_stalls, status.last_observation_stall_at) == (1, at(630))


async def test_events_queued_before_a_stall_are_applied_before_it() -> None:
    h = Harness()
    h.service.mark_alive()
    h.stream(0)
    await h.service.tick()
    h.trade("a", 59, price="120")  # received at 59.1, still queued when the host stalls
    for second in range(1, 67):
        h.clock.set(second)
        h.service.mark_alive()

    h.clock.set(630)
    await h.service.tick()

    (candle,) = h.store.rows.values()
    assert (candle.open_time, candle.close) == (T0, Decimal("120"))
    assert h.service.status().observation_stalls == 1


async def test_resume_after_stall_dedups_redelivered_trades_and_finalizes_later_candles() -> None:
    h = Harness(batch_size=100)
    h.service.mark_alive()
    h.stream(0)
    h.trade("a", 10, "0.5", "100")
    h.trade("b", 40, "0.25", "101")
    h.heartbeats(1, 80)
    h.trade("c", 80, "1", "105")  # in [10:01, 10:02), which the stall interrupts
    h.heartbeats(81, 85)
    await h.service.tick()

    h.clock.set(400)  # suspended from 85 s to 400 s while the stream stayed LIVE
    # After resuming, the provider redelivers trades it had already sent.
    for trade_id, seconds, quantity, price in (
        ("a", 10, "0.5", "100"),
        ("b", 40, "0.25", "101"),
        ("c", 80, "1", "105"),
    ):
        h.trade(trade_id, seconds, quantity, price, received=400.2)
    h.trade("g", 70, "9", "99", received=400.3)  # new, but its interval overlapped the stall
    h.trade("d", 401)  # [10:06, 10:07) began during the stall
    h.trade("e", 430, "2", "110")
    h.trade("f", 450, "1", "108")
    h.trade("e", 430, "2", "110", received=451)  # duplicate after resuming
    await h.service.tick()
    h.heartbeats(401, 486)
    await h.service.stop()

    rows = {(k[1], k[2]): c for k, c in h.store.rows.items()}
    assert set(rows) == {(TimeFrame.M1, T0), (TimeFrame.M1, at(420))}
    before = rows[(TimeFrame.M1, T0)]
    assert (before.open, before.high, before.low, before.close) == (
        Decimal("100"),
        Decimal("101"),
        Decimal("100"),
        Decimal("101"),
    )
    assert before.volume == Decimal("0.75")
    after = rows[(TimeFrame.M1, at(420))]
    assert (after.open, after.high, after.low, after.close) == (
        Decimal("110"),
        Decimal("110"),
        Decimal("108"),
        Decimal("108"),
    )
    assert after.volume == Decimal("3")

    published = h.published()
    gaps = [e for e in published if isinstance(e, CandleGapDetected)]
    assert {(g.reason, g.detail) for g in gaps} == {(GapReason.INCOMPLETE, "observation_stalled")}
    m1_gaps = [g for g in gaps if g.timeframe is TimeFrame.M1]
    assert (min(g.open_time for g in m1_gaps), max(g.close_time for g in m1_gaps)) == (
        at(60),
        at(420),
    )
    assert [(g.open_time, g.close_time) for g in gaps if g.timeframe is TimeFrame.M5] == [
        (T0, at(300))
    ]
    # Late trades into intervals that were never finalized do not request corrections.
    assert not [e for e in published if isinstance(e, CandleCorrectionRequired)]

    status = h.service.status()
    (series,) = status.series
    assert (series.trades, series.duplicate_trades) == (7, 4)
    assert status.observation_stalls == 1
    m1 = next(tf for tf in series.timeframes if tf.timeframe is TimeFrame.M1)
    assert (m1.counters.finalized, m1.counters.late_trades) == (2, 1)
    assert status.persistence.persisted == 2


async def test_regular_heartbeats_are_not_a_stall() -> None:
    h = Harness()
    h.service.mark_alive()
    h.stream(0)
    h.trade("a", 10)
    for second in range(3, 67, 3):  # exactly at the threshold, never above it
        h.clock.set(second)
        h.service.mark_alive()
    await h.service.tick()

    assert len(h.store.rows) == 1
    assert h.service.status().observation_stalls == 0


async def test_background_loop_processes_events() -> None:
    # The manual clock jumps without heartbeats, which would otherwise be a stall.
    h = Harness(stall_threshold=timedelta(hours=1))
    await h.service.start()
    try:
        h.stream(0)
        h.trade("a", 10)
        h.clock.set(65)
        # Any input wakes the loop; an unrelated instrument does not affect BTC.
        h.bus.publish(TradeStreamStatusChanged(ETH, SOURCE, TradeStreamState.LIVE, at(65)))
        async with asyncio.timeout(2):
            while not h.store.rows:
                await asyncio.sleep(0.001)
    finally:
        await h.service.stop()

    assert len(h.store.rows) == 1
