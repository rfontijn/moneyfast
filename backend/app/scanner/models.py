"""Typed scanner observations and lifecycle state."""

from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.market import DataQuality, Instrument, InstrumentId, OHLCVCandle, TimeFrame
from app.domain.market.values import UtcDatetime
from app.indicators.models import CandleGap, IndicatorSnapshot
from app.indicators.service import CalculationMetadata
from app.market_data.candles.events import GapReason
from app.market_data.events import TradeStreamState
from app.market_data.status import ConnectionState, SubscriptionState
from app.scanner.settings import ScannerWatchTarget


class _ScannerModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ScanTarget(ScannerWatchTarget):
    timeframe: TimeFrame


class ScanOutcome(StrEnum):
    READY = "ready"
    WARMING_UP = "warming_up"
    UNAVAILABLE = "unavailable"
    INVALID = "invalid"
    ERROR = "error"


class ScanReason(StrEnum):
    INSTRUMENT_UNKNOWN = "instrument_unknown"
    INSTRUMENT_INACTIVE = "instrument_inactive"
    UNSUPPORTED_MARKET_TYPE = "unsupported_market_type"
    MAPPING_MISSING = "mapping_missing"
    MAPPING_MISMATCH = "mapping_mismatch"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_NOT_CONNECTED = "provider_not_connected"
    MARKET_NOT_AVAILABLE = "market_not_available"
    MARKET_NOT_SUBSCRIBED = "market_not_subscribed"
    TRADES_UNAVAILABLE = "trades_unavailable"
    TRADES_STALE = "trades_stale"
    TRADES_INVALID = "trades_invalid"
    TRADE_TIMESTAMP_MISSING = "trade_timestamp_missing"
    TRADE_TIMESTAMP_INVALID = "trade_timestamp_invalid"
    TRADE_TIMESTAMP_TOO_OLD = "trade_timestamp_too_old"
    TRADE_TIMESTAMP_FROM_FUTURE = "trade_timestamp_from_future"
    AGGREGATION_UNAVAILABLE = "aggregation_unavailable"
    AGGREGATION_INPUT_PENDING = "aggregation_input_pending"
    AGGREGATION_INPUT_DROPPED = "aggregation_input_dropped"
    AGGREGATION_INPUT_UNKNOWN = "aggregation_input_unknown"
    SERIES_UNAVAILABLE = "series_unavailable"
    STREAM_NOT_LIVE = "stream_not_live"
    TIMEFRAME_UNAVAILABLE = "timeframe_unavailable"
    CANDLE_QUALITY_UNAVAILABLE = "candle_quality_unavailable"
    CANDLE_QUALITY_INVALID = "candle_quality_invalid"
    FEED_CHANGED_DURING_SCAN = "feed_changed_during_scan"
    FEED_CHANGED_SINCE_SCAN = "feed_changed_since_scan"
    EXPECTED_CANDLE_MISSING = "expected_candle_missing"
    CANDLE_GAP_CONFLICT = "candle_gap_conflict"
    NO_TRADES = "no_trades"
    INCOMPLETE_COVERAGE = "incomplete_coverage"
    FINALIZED_NOT_PERSISTED = "finalized_not_persisted"
    WARMING_UP = "warming_up"
    INVALID_CANDLE_DATA = "invalid_candle_data"
    DATABASE_ERROR = "database_error"
    UNEXPECTED_ERROR = "unexpected_error"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    SCAN_CANCELLED = "scan_cancelled"
    CORRECTIONS_OBSERVED = "corrections_observed"
    UNVERIFIABLE_LATE_TRADES = "unverifiable_late_trades"
    CANDLE_INTEGRITY_UNKNOWN = "candle_integrity_unknown"
    CANDLE_INTEGRITY_COUNTER_REGRESSED = "candle_integrity_counter_regressed"
    CANDLE_TOO_OLD = "candle_too_old"
    CANDLE_FROM_FUTURE = "candle_from_future"
    RESULT_TOO_OLD = "result_too_old"
    RESULT_FROM_FUTURE = "result_from_future"
    TARGET_INTERVAL_CHANGED = "target_interval_changed"
    RESULT_NOT_READY = "result_not_ready"
    RUN_NOT_COMPLETED = "run_not_completed"


class ScanRunOutcome(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ScannerState(StrEnum):
    DISABLED = "disabled"
    IDLE = "idle"
    RUNNING = "running"
    STOPPED = "stopped"


class MetricReason(StrEnum):
    INSUFFICIENT_HISTORY = "insufficient_history"
    ZERO_VOLUME_AVERAGE = "zero_volume_average"


class MetricValue(_ScannerModel):
    value: Decimal | None
    reason: MetricReason | None = None


class ScanMetrics(_ScannerModel):
    candle_return_percent: MetricValue
    atr_percent: MetricValue
    relative_volume: MetricValue


class InputTrace(_ScannerModel):
    candle_count: int = Field(ge=0)
    first_open_time: UtcDatetime | None
    last_open_time: UtcDatetime | None
    sha256: str | None


class FeedObservation(_ScannerModel):
    captured_at: UtcDatetime
    provider_state: ConnectionState | None
    connected_since: UtcDatetime | None
    reconnect_count: int | None
    subscription: SubscriptionState | None
    provider_instrument_id: InstrumentId | None
    trade_quality: DataQuality | None
    trade_last_received_at: UtcDatetime | None
    trade_last_event_at: UtcDatetime | None = None
    stream_state: TradeStreamState | None
    coverage_start: UtcDatetime | None
    candle_quality: DataQuality | None
    last_finalized_open_time: UtcDatetime | None
    expected_gap: GapReason | None
    persistence_pending: int | None
    persistence_last_error: str | None
    corrections_required: int | None
    unverifiable_late_trades: int | None
    latest_correction_open_time: UtcDatetime | None = None
    latest_unverifiable_late_open_time: UtcDatetime | None = None
    pending_input_events: int | None = None
    unhandled_dropped_input_events: int | None = None


class MarketScanResult(_ScannerModel):
    target: ScanTarget
    instrument: Instrument | None = None
    provider_market: str | None = None
    expected_open_time: UtcDatetime
    expected_close_time: UtcDatetime
    outcome: ScanOutcome
    reasons: tuple[ScanReason, ...] = ()
    warnings: tuple[ScanReason, ...] = ()
    feed_before: FeedObservation | None = None
    feed_after: FeedObservation | None = None
    candle: OHLCVCandle | None = None
    indicators: IndicatorSnapshot | None = None
    calculation: CalculationMetadata | None = None
    gaps: tuple[CandleGap, ...] = ()
    input_trace: InputTrace | None = None
    metrics: ScanMetrics | None = None


class ScanRun(_ScannerModel):
    scan_id: UUID
    scanner_version: str
    as_of: UtcDatetime
    started_at: UtcDatetime
    finished_at: UtcDatetime
    duration_ms: float = Field(ge=0)
    outcome: ScanRunOutcome
    reasons: tuple[ScanReason, ...] = ()
    expected_count: int = Field(ge=0)
    processed_count: int = Field(ge=0)
    ready_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    results: tuple[MarketScanResult, ...]


class ScannerStatus(_ScannerModel):
    enabled: bool
    state: ScannerState
    interval_seconds: int
    deadline_seconds: int
    settlement_delay_seconds: float
    target_count: int
    next_run_at: UtcDatetime | None
    last_started_at: UtcDatetime | None
    last_finished_at: UtcDatetime | None
    last_scan_id: UUID | None
    last_outcome: ScanRunOutcome | None
    last_duration_ms: float | None
    last_error: str | None
    runs: int
    skipped_ticks: int


class TargetValidity(_ScannerModel):
    target: ScanTarget
    is_current: bool
    reasons: tuple[ScanReason, ...]


class ScannerResults(_ScannerModel):
    run: ScanRun
    checked_at: UtcDatetime
    age_seconds: float
    max_age_seconds: int
    validity: tuple[TargetValidity, ...]
    current_ready_targets: tuple[ScanTarget, ...]
