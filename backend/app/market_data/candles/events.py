"""Events published by the candle aggregator.

They carry generic domain models only. Candle events travel on their own
``CandleEventBus``; the aggregator never consumes them, so there is no loop.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.market import DataSourceId, InstrumentId, MarketTrade, OHLCVCandle, TimeFrame
from app.market_data.bus import EventBus


class CandleState(StrEnum):
    OPEN = "open"
    FINALIZED = "finalized"


class IntervalOutcome(StrEnum):
    """How a completed interval was decided."""

    FINALIZED = "finalized"
    NO_TRADES = "no_trades"
    INCOMPLETE = "incomplete"


class GapReason(StrEnum):
    # The trade stream was live for the whole interval and no trade was executed.
    NO_TRADES = "no_trades"
    # The trade stream was not continuously live: trades may be missing, so no
    # candle is produced even if some trades were observed.
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class CandleUpdated:
    """An OPEN candle changed. ``complete_so_far`` is False when trades are already known to be
    missing; such a candle will not be finalized."""

    candle: OHLCVCandle
    trade_count: int
    complete_so_far: bool
    state: CandleState = CandleState.OPEN


@dataclass(frozen=True, slots=True)
class CandleFinalized:
    candle: OHLCVCandle
    trade_count: int
    finalized_at: datetime
    state: CandleState = CandleState.FINALIZED


@dataclass(frozen=True, slots=True)
class CandleGapDetected:
    """No candle exists for ``[open_time, close_time)``; ``reason`` says why."""

    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    open_time: datetime
    close_time: datetime
    reason: GapReason
    observed_trades: int
    detail: str | None
    detected_at: datetime


@dataclass(frozen=True, slots=True)
class CandleCorrectionRequired:
    """A trade arrived for an interval that was already decided.

    The decided candle (or empty interval) is left unchanged; a correction
    mechanism, such as REST backfill, must resolve it explicitly.
    """

    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    open_time: datetime
    previous_outcome: IntervalOutcome
    trade: MarketTrade
    detected_at: datetime


CandleEvent = CandleUpdated | CandleFinalized | CandleGapDetected | CandleCorrectionRequired


class CandleEventBus(EventBus[CandleEvent]):
    """Bus for candle events; separate from the market-data bus the aggregator consumes."""
