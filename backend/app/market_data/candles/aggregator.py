"""Pure, deterministic OHLCV aggregation of generic public trades.

The aggregator holds no clock and performs no I/O: time advances only through
the timestamps of the events it is given, which makes every decision
reproducible in tests.

Policies:

* Ordering: OHLC is ordered by ``(trade.timestamp, trade.trade_id)``, never by
  arrival order, so out-of-order delivery and identical timestamps give the
  same candle.
* Deduplication: per ``(instrument, source)`` by ``trade_id``; trades without
  an identifier are rejected as invalid.
* Coverage: an interval ``[open, close)`` is finalized only when the
  provider's trade stream has been continuously ``LIVE`` since at or before
  ``open`` and ``close + allowed_lateness`` has passed. Silence never
  finalizes on its own; a provider that never reports ``LIVE`` produces no
  candles.
* Empty intervals: a covered interval without trades is reported as a
  ``no_trades`` gap; no synthetic zero-volume candle is created.
* Incomplete intervals: an interval that was not fully covered is reported
  as an ``incomplete`` gap and its partial candle is discarded.
* Late trades: a trade for an already decided interval never changes it. If
  the interval was finalized or reported empty, ``CandleCorrectionRequired``
  is published; for incomplete intervals the trade is only counted. Each
  timeframe decides independently, so a trade can be late for 1m and still
  on time for 5m.
"""

import bisect
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, Inexact, localcontext

from app.domain.market import (
    DataQuality,
    DataQualityStatus,
    DataSourceId,
    InstrumentId,
    MarketTrade,
    OHLCVCandle,
    TimeFrame,
)
from app.market_data.candles.events import (
    CandleCorrectionRequired,
    CandleEvent,
    CandleFinalized,
    CandleGapDetected,
    CandleUpdated,
    GapReason,
    IntervalOutcome,
)
from app.market_data.candles.status import (
    GapStatus,
    OpenCandleStatus,
    SeriesStatus,
    TimeFrameCounters,
    TimeFrameStatus,
)
from app.market_data.events import TradeStreamState, TradeStreamStatusChanged

logger = logging.getLogger(__name__)

# Trades stamped further than this ahead of their local receive time are invalid.
MAX_FUTURE_SKEW = timedelta(seconds=10)
# Decided intervals are remembered this long, to classify late trades.
HISTORY_RETENTION = timedelta(hours=1)
_RECENT_GAPS = 20
# Volume sums are exact; a sum needing more digits than this is rejected.
_SUM_PRECISION = 100

type SeriesKey = tuple[InstrumentId, DataSourceId]


@dataclass(slots=True)
class _Builder:
    open_key: tuple[datetime, str]
    open: Decimal
    close_key: tuple[datetime, str]
    close: Decimal
    high: Decimal
    low: Decimal
    volume: Decimal
    count: int = 1

    def add(self, key: tuple[datetime, str], price: Decimal, volume: Decimal) -> None:
        if key < self.open_key:
            self.open_key, self.open = key, price
        if key > self.close_key:
            self.close_key, self.close = key, price
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.volume = volume
        self.count += 1


@dataclass(slots=True)
class _Decided:
    start: datetime
    end: datetime
    outcome: IntervalOutcome


@dataclass(slots=True)
class _Frame:
    timeframe: TimeFrame
    next_open: datetime
    builders: dict[datetime, _Builder] = field(default_factory=dict)
    history: deque[_Decided] = field(default_factory=deque)
    recent_gaps: deque[GapStatus] = field(default_factory=lambda: deque(maxlen=_RECENT_GAPS))
    last_outcome: IntervalOutcome | None = None
    last_finalized: OHLCVCandle | None = None
    finalized: int = 0
    no_trades: int = 0
    incomplete: int = 0
    late: int = 0
    corrections: int = 0
    unverifiable_late: int = 0
    latest_correction_open_time: datetime | None = None
    latest_unverifiable_late_open_time: datetime | None = None

    def outcome_of(self, open_time: datetime) -> IntervalOutcome | None:
        index = bisect.bisect_right(self.history, open_time, key=lambda d: d.start) - 1
        if index >= 0 and open_time < self.history[index].end:
            return self.history[index].outcome
        return None

    def remember(self, start: datetime, end: datetime, outcome: IntervalOutcome) -> None:
        last = self.history[-1] if self.history else None
        if last is not None and last.outcome is outcome and last.end == start:
            last.end = end
        else:
            self.history.append(_Decided(start, end, outcome))
        self.last_outcome = outcome

    def prune(self, before: datetime) -> None:
        while self.history and self.history[0].end <= before:
            self.history.popleft()


@dataclass(slots=True)
class _Series:
    instrument_id: InstrumentId
    source: DataSourceId
    frames: dict[TimeFrame, _Frame]
    stream_state: TradeStreamState | None = None
    coverage_start: datetime | None = None
    last_interruption: str | None = None
    seen: dict[str, datetime] = field(default_factory=dict)
    seen_order: deque[tuple[datetime, str]] = field(default_factory=deque)
    trades: int = 0
    duplicates: int = 0
    invalid: int = 0

    def covers(self, open_time: datetime) -> bool:
        return self.coverage_start is not None and self.coverage_start <= open_time


class CandleAggregator:
    def __init__(self, timeframes: Sequence[TimeFrame], allowed_lateness: timedelta) -> None:
        if not timeframes:
            raise ValueError("at least one timeframe is required")
        if allowed_lateness < timedelta(0):
            raise ValueError("allowed_lateness must not be negative")
        self.timeframes = tuple(sorted(set(timeframes), key=lambda tf: tf.duration))
        self.allowed_lateness = allowed_lateness
        longest = self.timeframes[-1].duration
        # Trade ids outlive the decision history, so an old duplicate is never
        # mistaken for a new late trade of a still-remembered interval.
        self._seen_retention = HISTORY_RETENTION + longest + MAX_FUTURE_SKEW + allowed_lateness
        self._series: dict[SeriesKey, _Series] = {}
        self._now: datetime | None = None

    @property
    def now(self) -> datetime | None:
        return self._now

    def on_trade(self, trade: MarketTrade, received_at: datetime) -> list[CandleEvent]:
        events = self.advance(received_at)
        series = self._get_series(trade.instrument_id, trade.source, received_at)
        if trade.trade_id is None:
            return events + self._reject(series, "missing_trade_id")
        if trade.timestamp > received_at + MAX_FUTURE_SKEW:
            return events + self._reject(series, "future_timestamp")
        if trade.trade_id in series.seen:
            series.duplicates += 1
            return events

        key = (trade.timestamp, trade.trade_id)
        on_time: list[tuple[_Frame, datetime, Decimal]] = []
        late: list[tuple[_Frame, datetime]] = []
        for frame in series.frames.values():
            open_time = frame.timeframe.interval_start(trade.timestamp)
            if open_time < frame.next_open:
                late.append((frame, open_time))
                continue
            builder = frame.builders.get(open_time)
            if builder is None:
                on_time.append((frame, open_time, trade.quantity))
                continue
            volume = _exact_sum(builder.volume, trade.quantity)
            if volume is None:
                return events + self._reject(series, "inexact_volume")
            on_time.append((frame, open_time, volume))

        self._remember_trade_id(series, trade.trade_id)
        series.trades += 1
        for frame, open_time, volume in on_time:
            builder = frame.builders.get(open_time)
            if builder is None:
                builder = _Builder(
                    key, trade.price, key, trade.price, trade.price, trade.price, volume
                )
                frame.builders[open_time] = builder
            else:
                builder.add(key, trade.price, volume)
            events.append(
                CandleUpdated(
                    candle=_candle(series, frame.timeframe, open_time, builder, is_final=False),
                    trade_count=builder.count,
                    complete_so_far=series.covers(open_time),
                )
            )
        for frame, open_time in late:
            events.extend(self._late(series, frame, open_time, trade))
        return events

    def on_stream_status(self, event: TradeStreamStatusChanged) -> list[CandleEvent]:
        events = self.advance(event.at)
        # Coverage can never start before what has already been observed.
        at = max(event.at, self._now) if self._now is not None else event.at
        series = self._get_series(event.instrument_id, event.source, at)
        if event.state is TradeStreamState.LIVE:
            if series.stream_state is TradeStreamState.LIVE:
                # LIVE without a preceding INTERRUPTED: an interruption was missed.
                series.coverage_start = at
                series.last_interruption = event.reason or "unexpected_resubscription"
            else:
                series.coverage_start = at
        else:
            series.coverage_start = None
            series.last_interruption = event.reason or "interrupted"
        series.stream_state = event.state
        return events

    def on_input_dropped(self, at: datetime) -> list[CandleEvent]:
        """Some input events were lost (queue overflow); treat it as a loss for every series."""
        events = self.advance(at)
        for series in self._series.values():
            if series.coverage_start is not None:
                series.coverage_start = at
                series.last_interruption = "input_events_dropped"
        return events

    def on_observation_gap(self, start: datetime, end: datetime) -> list[CandleEvent]:
        """Nothing was observed between ``start`` and ``end`` (for example a suspended host).

        Intervals due by ``start`` are decided normally; coverage of every live
        series restarts at ``end``, so intervals overlapping the gap become
        ``incomplete`` instead of being finalized or reported as ``no_trades``.
        """
        events = self.advance(start)
        for series in self._series.values():
            if series.coverage_start is not None:
                series.coverage_start = max(end, series.coverage_start)
                series.last_interruption = "observation_stalled"
        return events + self.advance(end)

    def advance(self, now: datetime) -> list[CandleEvent]:
        """Decide every interval whose ``close + allowed_lateness`` is at or before ``now``."""
        if now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if self._now is not None and now <= self._now:
            return []
        self._now = now
        events: list[CandleEvent] = []
        for series in self._series.values():
            for frame in series.frames.values():
                self._decide_due(series, frame, now, events)
                frame.prune(now - HISTORY_RETENTION)
            self._prune_seen(series, now)
        return events

    def next_deadline(self) -> datetime | None:
        deadlines = [
            frame.next_open + frame.timeframe.duration + self.allowed_lateness
            for series in self._series.values()
            for frame in series.frames.values()
        ]
        return min(deadlines, default=None)

    def status(self) -> tuple[SeriesStatus, ...]:
        return tuple(self._series_status(series) for series in self._series.values())

    def _get_series(
        self, instrument_id: InstrumentId, source: DataSourceId, at: datetime
    ) -> _Series:
        key = (instrument_id, source)
        series = self._series.get(key)
        if series is None:
            frames = {tf: _Frame(tf, tf.interval_start(at)) for tf in self.timeframes}
            series = _Series(instrument_id, source, frames)
            self._series[key] = series
        return series

    def _reject(self, series: _Series, reason: str) -> list[CandleEvent]:
        series.invalid += 1
        if series.coverage_start is not None:
            # A rejected trade is a missing trade: restart coverage from now.
            series.coverage_start = self._now
            series.last_interruption = "invalid_trade"
        logger.warning(
            "Rejected trade for candle aggregation",
            extra={
                "event": "candles.trade_rejected",
                "provider": series.source,
                "instrument_id": str(series.instrument_id),
                "reason": reason,
                "count": series.invalid,
            },
        )
        return []

    def _late(
        self, series: _Series, frame: _Frame, open_time: datetime, trade: MarketTrade
    ) -> list[CandleEvent]:
        frame.late += 1
        outcome = frame.outcome_of(open_time)
        if outcome is None:
            frame.unverifiable_late += 1
            frame.latest_unverifiable_late_open_time = max(
                frame.latest_unverifiable_late_open_time or open_time, open_time
            )
            logger.info(
                "Trade is older than the candle history",
                extra={
                    "event": "candles.late_trade_unverifiable",
                    "provider": series.source,
                    "instrument_id": str(series.instrument_id),
                    "timeframe": frame.timeframe.value,
                    "open_time": open_time.isoformat(),
                },
            )
            return []
        if outcome is IntervalOutcome.INCOMPLETE:
            return []
        frame.corrections += 1
        frame.latest_correction_open_time = max(
            frame.latest_correction_open_time or open_time, open_time
        )
        logger.warning(
            "Late trade for a decided candle interval",
            extra={
                "event": "candles.correction_required",
                "provider": series.source,
                "instrument_id": str(series.instrument_id),
                "timeframe": frame.timeframe.value,
                "open_time": open_time.isoformat(),
                "reason": outcome.value,
            },
        )
        return [
            CandleCorrectionRequired(
                instrument_id=series.instrument_id,
                source=series.source,
                timeframe=frame.timeframe,
                open_time=open_time,
                previous_outcome=outcome,
                trade=trade,
                detected_at=self._now or trade.timestamp,
            )
        ]

    def _decide_due(
        self, series: _Series, frame: _Frame, now: datetime, events: list[CandleEvent]
    ) -> None:
        duration = frame.timeframe.duration
        # Consecutive empty intervals with the same outcome are reported as one gap.
        empty: tuple[datetime, IntervalOutcome] | None = None
        while frame.next_open + duration + self.allowed_lateness <= now:
            open_time = frame.next_open
            frame.next_open = open_time + duration
            builder = frame.builders.pop(open_time, None)
            covered = series.covers(open_time)
            if builder is None:
                outcome = IntervalOutcome.NO_TRADES if covered else IntervalOutcome.INCOMPLETE
                if empty is not None and empty[1] is not outcome:
                    self._gap(series, frame, empty[0], open_time, empty[1], 0, events)
                    empty = None
                if empty is None:
                    empty = (open_time, outcome)
                frame.remember(open_time, open_time + duration, outcome)
                continue
            if empty is not None:
                self._gap(series, frame, empty[0], open_time, empty[1], 0, events)
                empty = None
            if covered:
                candle = _candle(series, frame.timeframe, open_time, builder, is_final=True)
                frame.finalized += 1
                frame.last_finalized = candle
                frame.remember(open_time, candle.close_time, IntervalOutcome.FINALIZED)
                events.append(CandleFinalized(candle, builder.count, now))
            else:
                frame.remember(open_time, open_time + duration, IntervalOutcome.INCOMPLETE)
                self._gap(
                    series,
                    frame,
                    open_time,
                    open_time + duration,
                    IntervalOutcome.INCOMPLETE,
                    builder.count,
                    events,
                )
        if empty is not None:
            self._gap(series, frame, empty[0], frame.next_open, empty[1], 0, events)

    def _gap(
        self,
        series: _Series,
        frame: _Frame,
        start: datetime,
        end: datetime,
        outcome: IntervalOutcome,
        observed: int,
        events: list[CandleEvent],
    ) -> None:
        intervals = (end - start) // frame.timeframe.duration
        if outcome is IntervalOutcome.NO_TRADES:
            reason, detail = GapReason.NO_TRADES, None
            frame.no_trades += intervals
        else:
            reason = GapReason.INCOMPLETE
            if series.last_interruption is not None:
                detail = series.last_interruption
            elif series.coverage_start is None:
                detail = "stream_not_live"
            else:
                detail = "coverage_started_after_open"
            frame.incomplete += intervals
        gap = CandleGapDetected(
            instrument_id=series.instrument_id,
            source=series.source,
            timeframe=frame.timeframe,
            open_time=start,
            close_time=end,
            reason=reason,
            observed_trades=observed,
            detail=detail,
            detected_at=self._now or end,
        )
        frame.recent_gaps.append(
            GapStatus(
                open_time=start,
                close_time=end,
                reason=reason,
                observed_trades=observed,
                detail=detail,
            )
        )
        if reason is GapReason.INCOMPLETE:
            logger.warning(
                "Candle interval is incomplete; no candle produced",
                extra={
                    "event": "candles.gap_detected",
                    "provider": series.source,
                    "instrument_id": str(series.instrument_id),
                    "timeframe": frame.timeframe.value,
                    "open_time": start.isoformat(),
                    "reason": detail,
                    "count": observed,
                },
            )
        events.append(gap)

    def _remember_trade_id(self, series: _Series, trade_id: str) -> None:
        at = self._now
        assert at is not None
        series.seen[trade_id] = at
        series.seen_order.append((at, trade_id))

    def _prune_seen(self, series: _Series, now: datetime) -> None:
        cutoff = now - self._seen_retention
        while series.seen_order and series.seen_order[0][0] < cutoff:
            _, trade_id = series.seen_order.popleft()
            series.seen.pop(trade_id, None)

    def _series_status(self, series: _Series) -> SeriesStatus:
        return SeriesStatus(
            instrument_id=series.instrument_id,
            source=series.source,
            stream_state=series.stream_state,
            coverage_start=series.coverage_start,
            last_interruption=series.last_interruption,
            trades=series.trades,
            duplicate_trades=series.duplicates,
            invalid_trades=series.invalid,
            timeframes=tuple(self._frame_status(series, f) for f in series.frames.values()),
        )

    def _frame_status(self, series: _Series, frame: _Frame) -> TimeFrameStatus:
        if series.stream_state is not TradeStreamState.LIVE:
            quality = DataQuality(
                status=DataQualityStatus.STALE,
                reason="Trade stream is not live; candles are not being finalized",
            )
        elif frame.last_outcome is IntervalOutcome.INCOMPLETE:
            quality = DataQuality(
                status=DataQualityStatus.MISSING,
                reason="The most recent interval had incomplete trade coverage",
            )
        else:
            quality = DataQuality(status=DataQualityStatus.CURRENT)
        open_candles = tuple(
            OpenCandleStatus(
                candle=_candle(series, frame.timeframe, open_time, builder, is_final=False),
                trade_count=builder.count,
                complete_so_far=series.covers(open_time),
            )
            for open_time, builder in sorted(frame.builders.items())
        )
        return TimeFrameStatus(
            timeframe=frame.timeframe,
            quality=quality,
            next_open_time=frame.next_open,
            last_outcome=frame.last_outcome,
            last_finalized=frame.last_finalized,
            open_candles=open_candles,
            recent_gaps=tuple(frame.recent_gaps),
            counters=TimeFrameCounters(
                finalized=frame.finalized,
                no_trade_intervals=frame.no_trades,
                incomplete_intervals=frame.incomplete,
                late_trades=frame.late,
                corrections_required=frame.corrections,
                unverifiable_late_trades=frame.unverifiable_late,
            ),
            latest_correction_open_time=frame.latest_correction_open_time,
            latest_unverifiable_late_open_time=frame.latest_unverifiable_late_open_time,
        )


def _exact_sum(left: Decimal, right: Decimal) -> Decimal | None:
    with localcontext() as context:
        context.prec = _SUM_PRECISION
        context.traps[Inexact] = True
        try:
            return left + right
        except Inexact:
            return None


def _candle(
    series: _Series, timeframe: TimeFrame, open_time: datetime, builder: _Builder, *, is_final: bool
) -> OHLCVCandle:
    return OHLCVCandle(
        instrument_id=series.instrument_id,
        timeframe=timeframe,
        open_time=open_time,
        close_time=timeframe.interval_end(open_time),
        open=builder.open,
        high=builder.high,
        low=builder.low,
        close=builder.close,
        volume=builder.volume,
        is_final=is_final,
        source=series.source,
    )
