"""Read-only health snapshot of candle aggregation."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.domain.market import DataQuality, DataSourceId, InstrumentId, OHLCVCandle, TimeFrame
from app.domain.market.values import UtcDatetime
from app.market_data.candles.events import GapReason, IntervalOutcome
from app.market_data.events import TradeStreamState


class _StatusModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class OpenCandleStatus(_StatusModel):
    candle: OHLCVCandle
    trade_count: int
    complete_so_far: bool


class GapStatus(_StatusModel):
    open_time: datetime
    close_time: datetime
    reason: GapReason
    observed_trades: int
    detail: str | None


class TimeFrameCounters(_StatusModel):
    finalized: int = 0
    no_trade_intervals: int = 0
    incomplete_intervals: int = 0
    late_trades: int = 0
    corrections_required: int = 0
    unverifiable_late_trades: int = 0


class TimeFrameStatus(_StatusModel):
    timeframe: TimeFrame
    quality: DataQuality
    next_open_time: datetime
    last_outcome: IntervalOutcome | None
    last_finalized: OHLCVCandle | None
    open_candles: tuple[OpenCandleStatus, ...]
    recent_gaps: tuple[GapStatus, ...]
    counters: TimeFrameCounters
    latest_correction_open_time: UtcDatetime | None = None
    latest_unverifiable_late_open_time: UtcDatetime | None = None


class SeriesStatus(_StatusModel):
    instrument_id: InstrumentId
    source: DataSourceId
    stream_state: TradeStreamState | None
    coverage_start: datetime | None
    last_interruption: str | None
    trades: int
    duplicate_trades: int
    invalid_trades: int
    timeframes: tuple[TimeFrameStatus, ...]


class PersistenceStatus(_StatusModel):
    pending: int
    persisted: int
    duplicates: int
    rejected: int
    dropped: int
    failed_attempts: int
    last_error: str | None
    last_flush_at: datetime | None


class CandleAggregationStatus(_StatusModel):
    timeframes: tuple[TimeFrame, ...]
    allowed_lateness_seconds: float
    dropped_input_events: int
    # Times the process was not running (for example a suspended host) for
    # longer than the stall threshold; affected intervals become incomplete.
    observation_stalls: int
    last_observation_stall_at: datetime | None
    series: tuple[SeriesStatus, ...]
    persistence: PersistenceStatus
    pending_input_events: int | None = None
    unhandled_dropped_input_events: int | None = None
