"""Deterministic tests of the pure candle aggregator; time is driven by event timestamps."""

import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from app.domain.market import DataQualityStatus, InstrumentId, MarketTrade, TimeFrame
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.events import (
    CandleCorrectionRequired,
    CandleEvent,
    CandleFinalized,
    CandleGapDetected,
    CandleUpdated,
    GapReason,
    IntervalOutcome,
)
from app.market_data.events import TradeStreamState, TradeStreamStatusChanged

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-feed"
LATENESS = timedelta(seconds=5)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_trade(
    trade_id: str | None, seconds: float, price: str = "100", quantity: str = "1", **overrides: Any
) -> MarketTrade:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "trade_id": trade_id,
        "price": Decimal(price),
        "quantity": Decimal(quantity),
        "timestamp": at(seconds),
        "source": SOURCE,
    }
    return MarketTrade(**(values | overrides))


class Feed:
    """Drives an aggregator and collects every event it emits."""

    def __init__(
        self, timeframes: tuple[TimeFrame, ...] = (TimeFrame.M1, TimeFrame.M5), **kwargs: Any
    ) -> None:
        self.aggregator = CandleAggregator(timeframes, kwargs.get("lateness", LATENESS))
        self.events: list[CandleEvent] = []

    def stream(
        self,
        seconds: float,
        state: TradeStreamState = TradeStreamState.LIVE,
        reason: str | None = None,
        instrument: InstrumentId = BTC,
    ) -> None:
        event = TradeStreamStatusChanged(instrument, SOURCE, state, at(seconds), reason)
        self.events += self.aggregator.on_stream_status(event)

    def trade(
        self,
        trade_id: str | None,
        seconds: float,
        price: str = "100",
        quantity: str = "1",
        *,
        received: float | None = None,
        **overrides: Any,
    ) -> None:
        trade = make_trade(trade_id, seconds, price, quantity, **overrides)
        received_at = at(seconds + 0.1 if received is None else received)
        self.events += self.aggregator.on_trade(trade, received_at)

    def advance(self, seconds: float) -> None:
        self.events += self.aggregator.advance(at(seconds))

    def finalized(self, timeframe: TimeFrame = TimeFrame.M1) -> list[CandleFinalized]:
        return [
            e
            for e in self.events
            if isinstance(e, CandleFinalized) and e.candle.timeframe is timeframe
        ]

    def gaps(self, timeframe: TimeFrame = TimeFrame.M1) -> list[CandleGapDetected]:
        return [
            e for e in self.events if isinstance(e, CandleGapDetected) and e.timeframe is timeframe
        ]

    def corrections(self) -> list[CandleCorrectionRequired]:
        return [e for e in self.events if isinstance(e, CandleCorrectionRequired)]

    def frame(self, timeframe: TimeFrame = TimeFrame.M1, index: int = 0) -> Any:
        series = self.aggregator.status()[index]
        return next(f for f in series.timeframes if f.timeframe is timeframe)


def live_feed(**kwargs: Any) -> Feed:
    feed = Feed(**kwargs)
    feed.stream(0)
    return feed


# -- basic aggregation --------------------------------------------------------------------


def test_single_trade_produces_a_finalized_candle() -> None:
    feed = live_feed()
    feed.trade("t1", 10, "100.5", "0.25")
    feed.advance(65)

    (event,) = feed.finalized()
    candle = event.candle
    assert (candle.open_time, candle.close_time) == (T0, at(60))
    assert candle.open == candle.high == candle.low == candle.close == Decimal("100.5")
    assert candle.volume == Decimal("0.25")
    assert candle.is_final
    assert candle.source == SOURCE
    assert event.trade_count == 1
    assert event.finalized_at == at(65)


def test_multiple_trades_give_exact_ohlcv() -> None:
    feed = live_feed()
    for trade_id, second, price, quantity in [
        ("a", 1, "100.0", "0.1"),
        ("b", 2, "105.5", "0.2"),
        ("c", 3, "98.25", "0.3"),
        ("d", 4, "101.0", "0.4"),
    ]:
        feed.trade(trade_id, second, price, quantity)
    feed.advance(65)

    (event,) = feed.finalized()
    candle = event.candle
    assert (candle.open, candle.high, candle.low, candle.close) == (
        Decimal("100.0"),
        Decimal("105.5"),
        Decimal("98.25"),
        Decimal("101.0"),
    )
    assert candle.volume == Decimal("1.0")
    assert event.trade_count == 4


def test_one_and_five_minute_boundaries_are_utc_aligned() -> None:
    feed = live_feed()
    feed.trade("a", 59.999999, "100")
    feed.trade("b", 60, "101")  # exactly on the 1m boundary: next candle
    feed.trade("c", 299.999999, "102")
    feed.trade("d", 300, "103")  # exactly on the 5m boundary: next candle
    feed.advance(605)

    one_minute = {e.candle.open_time: e.candle.close for e in feed.finalized(TimeFrame.M1)}
    assert one_minute == {
        T0: Decimal("100"),
        at(60): Decimal("101"),
        at(240): Decimal("102"),
        at(300): Decimal("103"),
    }
    five = feed.finalized(TimeFrame.M5)
    assert [(e.candle.open_time, e.candle.close_time) for e in five] == [
        (T0, at(300)),
        (at(300), at(600)),
    ]
    assert five[0].candle.volume == Decimal("3")
    assert (five[0].candle.open, five[0].candle.close) == (Decimal("100"), Decimal("102"))


def test_open_candle_updates_are_not_final() -> None:
    feed = live_feed()
    feed.trade("a", 1, "100")
    feed.trade("b", 2, "101")

    updates = [e for e in feed.events if isinstance(e, CandleUpdated)]
    assert len(updates) == 4  # one per timeframe per trade
    last = [u for u in updates if u.candle.timeframe is TimeFrame.M1][-1]
    assert not last.candle.is_final
    assert last.trade_count == 2
    assert last.complete_so_far
    assert feed.finalized() == []
    (open_candle,) = feed.frame().open_candles
    assert open_candle.candle.close == Decimal("101")


# -- ordering and duplicates --------------------------------------------------------------


TRADES = [("a", 5, "100"), ("b", 15, "110"), ("c", 25, "90"), ("d", 35, "105")]


@pytest.mark.parametrize("order", list(itertools.permutations(range(len(TRADES)))))
def test_arrival_order_does_not_change_the_candle(order: tuple[int, ...]) -> None:
    feed = live_feed()
    for position, index in enumerate(order):
        trade_id, second, price = TRADES[index]
        feed.trade(trade_id, second, price, received=40 + position)
    feed.advance(65)

    (event,) = feed.finalized()
    candle = event.candle
    assert (candle.open, candle.high, candle.low, candle.close, candle.volume) == (
        Decimal("100"),
        Decimal("110"),
        Decimal("90"),
        Decimal("105"),
        Decimal("4"),
    )


def test_identical_timestamps_are_ordered_by_trade_id() -> None:
    feed = live_feed()
    feed.trade("t-b", 10, "200", received=10.1)
    feed.trade("t-a", 10, "100", received=10.2)
    feed.trade("t-c", 10, "300", received=10.3)
    feed.advance(65)

    candle = feed.finalized()[0].candle
    assert (candle.open, candle.close) == (Decimal("100"), Decimal("300"))


def test_duplicate_trade_ids_are_counted_once() -> None:
    feed = live_feed()
    feed.trade("t1", 10, "100", "0.5")
    feed.trade("t1", 10, "100", "0.5")
    feed.trade("t1", 20, "999", "9")  # same id, different content: still a duplicate
    feed.advance(65)

    (event,) = feed.finalized()
    assert event.candle.volume == Decimal("0.5")
    assert event.trade_count == 1
    series = feed.aggregator.status()[0]
    assert (series.trades, series.duplicate_trades) == (1, 2)


def test_trade_within_allowed_lateness_is_included() -> None:
    feed = live_feed()
    feed.trade("a", 30, "100")
    feed.advance(64.9)
    assert feed.finalized() == []
    feed.trade("b", 59.9, "120", received=64.95)
    feed.advance(65)

    (event,) = feed.finalized()
    assert event.candle.close == Decimal("120")
    assert event.trade_count == 2


def test_late_trade_after_finalization_requires_correction_and_keeps_candle() -> None:
    feed = live_feed()
    feed.trade("a", 30, "100", "1")
    feed.advance(65)
    feed.trade("late", 40, "150", "2", received=70)

    (correction,) = feed.corrections()
    assert correction.timeframe is TimeFrame.M1
    assert correction.open_time == T0
    assert correction.previous_outcome is IntervalOutcome.FINALIZED
    assert correction.trade.trade_id == "late"
    frame = feed.frame()
    assert frame.last_finalized.volume == Decimal("1")
    assert frame.counters.corrections_required == 1
    assert frame.latest_correction_open_time == T0
    # Still on time for the 5m candle, which therefore includes it.
    feed.advance(305)
    (five,) = feed.finalized(TimeFrame.M5)
    assert (five.candle.high, five.candle.volume) == (Decimal("150"), Decimal("3"))


def test_late_trade_for_empty_interval_requires_correction() -> None:
    feed = live_feed()
    feed.advance(65)
    feed.trade("late", 30, received=70)

    (correction,) = feed.corrections()
    assert correction.previous_outcome is IntervalOutcome.NO_TRADES


def test_late_trade_for_incomplete_interval_is_only_counted() -> None:
    feed = Feed()
    feed.stream(30)  # coverage starts mid-interval
    feed.advance(65)
    feed.trade("late", 40, received=70)

    assert feed.corrections() == []
    assert feed.frame().counters.late_trades == 1


def test_trade_older_than_tracking_is_unverifiable() -> None:
    feed = live_feed()
    feed.trade("old", -120, received=1)

    assert feed.corrections() == []
    counters = feed.frame().counters
    assert (counters.late_trades, counters.unverifiable_late_trades) == (1, 1)
    assert feed.frame().latest_unverifiable_late_open_time == at(-120)


def test_integrity_watermarks_are_latest_per_series_and_timeframe() -> None:
    feed = live_feed()
    feed.stream(0, instrument=ETH)
    feed.trade("first", 30)
    feed.advance(185)
    feed.trade("latest", 140, received=186)
    feed.trade("older", 20, received=187)
    feed.trade("unknown-latest", -60, received=188)
    feed.trade("unknown-older", -300, received=189)

    btc_minute = feed.frame(TimeFrame.M1)
    btc_five = feed.frame(TimeFrame.M5)
    eth_minute = feed.frame(TimeFrame.M1, index=1)
    assert btc_minute.latest_correction_open_time == at(120)
    assert btc_minute.latest_unverifiable_late_open_time == at(-60)
    assert btc_five.latest_correction_open_time is None
    assert btc_five.latest_unverifiable_late_open_time == at(-300)
    assert eth_minute.latest_correction_open_time is None
    assert eth_minute.latest_unverifiable_late_open_time is None


def test_duplicate_of_finalized_trade_is_not_a_correction() -> None:
    feed = live_feed()
    feed.trade("a", 30)
    feed.advance(65)
    feed.trade("a", 30, received=70)

    assert feed.corrections() == []


# -- lifecycle and coverage ---------------------------------------------------------------


def test_silence_never_finalizes_and_empty_intervals_are_no_trade_gaps() -> None:
    feed = live_feed()
    feed.advance(185)

    assert feed.finalized() == []
    (gap,) = feed.gaps()
    assert (gap.open_time, gap.close_time, gap.reason) == (T0, at(180), GapReason.NO_TRADES)
    assert gap.observed_trades == 0
    assert feed.frame().counters.no_trade_intervals == 3


def test_candles_are_not_finalized_without_live_stream() -> None:
    feed = Feed()
    feed.trade("a", 10)
    feed.advance(125)

    assert feed.finalized() == []
    gaps = feed.gaps()
    assert [(g.reason, g.detail, g.observed_trades) for g in gaps] == [
        (GapReason.INCOMPLETE, "stream_not_live", 1),
        (GapReason.INCOMPLETE, "stream_not_live", 0),
    ]
    assert feed.frame().quality.status is DataQualityStatus.STALE


def test_disconnect_makes_the_interval_incomplete() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.stream(30, TradeStreamState.INTERRUPTED, "connection_lost")
    feed.stream(40, TradeStreamState.LIVE, "subscribed")
    feed.trade("b", 50)
    feed.trade("c", 70)
    feed.advance(125)

    assert [e.candle.open_time for e in feed.finalized()] == [at(60)]
    (gap,) = feed.gaps()
    assert (gap.open_time, gap.reason, gap.detail, gap.observed_trades) == (
        T0,
        GapReason.INCOMPLETE,
        "connection_lost",
        2,
    )
    assert feed.finalized(TimeFrame.M5) == []


def test_interruption_during_grace_period_makes_interval_incomplete() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.stream(62, TradeStreamState.INTERRUPTED, "connection_lost")
    feed.advance(65)

    assert feed.finalized() == []
    assert feed.gaps()[0].reason is GapReason.INCOMPLETE


def test_restart_reports_the_first_partial_interval() -> None:
    feed = Feed()  # a fresh process: no state from before
    feed.stream(30)
    feed.trade("a", 40)
    feed.trade("b", 70)
    feed.advance(125)

    (gap,) = feed.gaps()
    assert (gap.open_time, gap.detail) == (T0, "coverage_started_after_open")
    assert [e.candle.open_time for e in feed.finalized()] == [at(60)]


def test_unexpected_live_without_interruption_restarts_coverage() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.stream(20, TradeStreamState.LIVE, "subscribed")
    feed.advance(65)

    (gap,) = feed.gaps()
    assert gap.reason is GapReason.INCOMPLETE


def test_dropped_input_events_break_coverage() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.events += feed.aggregator.on_input_dropped(at(20))
    feed.advance(125)

    (gap, *_) = feed.gaps()
    assert (gap.open_time, gap.detail) == (T0, "input_events_dropped")
    assert feed.finalized() == []


def test_observation_gap_never_finalizes_or_reports_silence_for_unobserved_time() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.trade("b", 70)
    feed.advance(70.5)
    # Suspended for 10 minutes while the stream was still LIVE.
    feed.events += feed.aggregator.on_observation_gap(at(70.5), at(670.5))

    assert [c.candle.open_time for c in feed.finalized()] == [T0]  # decided before the stall
    gaps = [(g.open_time, g.close_time, g.reason, g.detail) for g in feed.gaps()]
    assert gaps == [
        (at(60), at(120), GapReason.INCOMPLETE, "observation_stalled"),
        (at(120), at(660), GapReason.INCOMPLETE, "observation_stalled"),
    ]
    assert all(g.reason is GapReason.INCOMPLETE for g in feed.gaps(TimeFrame.M5))

    feed.trade("c", 680)  # [11:00, 11:01) began during the stall
    feed.trade("d", 730)
    feed.advance(790)

    assert [c.candle.open_time for c in feed.finalized()] == [T0, at(720)]
    assert feed.gaps()[-1].open_time == at(660)
    assert feed.frame().last_outcome is IntervalOutcome.FINALIZED


def test_zero_lateness_finalizes_at_close() -> None:
    feed = live_feed(lateness=timedelta(0))
    feed.trade("a", 10)
    feed.advance(60)

    assert len(feed.finalized()) == 1


def test_next_deadline_tracks_the_earliest_undecided_interval() -> None:
    feed = live_feed()
    assert feed.aggregator.next_deadline() == at(65)
    feed.advance(65)
    assert feed.aggregator.next_deadline() == at(125)


def test_time_never_moves_backwards() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.advance(65)
    feed.advance(30)

    assert feed.aggregator.now == at(65)
    assert len(feed.finalized()) == 1


def test_series_are_independent_per_instrument() -> None:
    feed = live_feed()
    feed.stream(0, instrument=ETH)
    feed.trade("a", 10)
    feed.trade("a", 10, instrument_id=ETH)  # same id on another instrument is not a duplicate
    feed.advance(65)

    assert {e.candle.instrument_id for e in feed.finalized()} == {BTC, ETH}


# -- data quality and invalid data --------------------------------------------------------


def test_trade_without_id_is_rejected_and_breaks_coverage() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.trade(None, 20)
    feed.advance(65)

    assert feed.finalized() == []
    assert feed.gaps()[0].detail == "invalid_trade"
    assert feed.aggregator.status()[0].invalid_trades == 1


def test_future_dated_trade_is_rejected() -> None:
    feed = live_feed()
    feed.trade("future", 30, received=15)

    series = feed.aggregator.status()[0]
    assert (series.trades, series.invalid_trades) == (0, 1)


def test_volume_that_cannot_be_summed_exactly_is_rejected() -> None:
    feed = live_feed()
    feed.trade("big", 10, quantity="1E+60")
    feed.trade("tiny", 20, quantity="1E-60")
    feed.advance(65)

    assert feed.aggregator.status()[0].invalid_trades == 1
    assert feed.finalized() == []


def test_decimal_precision_is_preserved() -> None:
    feed = live_feed()
    feed.trade("a", 10, "0.000000000000000001", "0.123456789012345678")
    feed.trade("b", 20, "0.000000000000000002", "0.000000000000000001")
    feed.advance(65)

    candle = feed.finalized()[0].candle
    assert candle.volume == Decimal("0.123456789012345679")
    assert isinstance(candle.volume, Decimal)
    assert candle.high == Decimal("0.000000000000000002")


def test_quality_reports_current_missing_and_stale() -> None:
    feed = live_feed()
    feed.trade("a", 10)
    feed.advance(65)
    assert feed.frame().quality.status is DataQualityStatus.CURRENT

    feed.stream(70, TradeStreamState.INTERRUPTED, "connection_lost")
    assert feed.frame().quality.status is DataQualityStatus.STALE

    feed.stream(80)
    feed.advance(125)
    assert feed.frame().quality.status is DataQualityStatus.MISSING
    feed.advance(185)
    assert feed.frame().quality.status is DataQualityStatus.CURRENT


def test_recent_gaps_are_exposed_in_status() -> None:
    feed = live_feed()
    feed.stream(10, TradeStreamState.INTERRUPTED, "connection_lost")
    feed.advance(65)

    (gap,) = feed.frame().recent_gaps
    assert (gap.reason, gap.detail) == (GapReason.INCOMPLETE, "connection_lost")


def test_invalid_configuration_is_rejected() -> None:
    with pytest.raises(ValueError):
        CandleAggregator((), LATENESS)
    with pytest.raises(ValueError):
        CandleAggregator((TimeFrame.M1,), timedelta(seconds=-1))
