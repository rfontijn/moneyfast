"""Pure data-readiness, timing and descriptive metric calculations."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from app.domain.market import DataQualityStatus, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
from app.indicators.settings import indicator_context
from app.market_data.candles.events import GapReason
from app.market_data.candles.status import CandleAggregationStatus, TimeFrameCounters
from app.market_data.channels import MarketDataChannel
from app.market_data.events import TradeStreamState
from app.market_data.status import ConnectionState, ProviderStatus, SubscriptionState
from app.scanner.models import (
    FeedObservation,
    MarketScanResult,
    MetricReason,
    MetricValue,
    ScanMetrics,
    ScanOutcome,
    ScanReason,
    ScanTarget,
)
from app.scanner.settings import (
    MAX_CANDLE_AGE_SECONDS,
    MAX_TRADE_EVENT_AGE_SECONDS,
    MAX_TRADE_EVENT_FUTURE_SECONDS,
    MAX_TRADE_RECEIPT_AGE_SECONDS,
)


@dataclass(frozen=True, slots=True)
class MarketDataSnapshot:
    captured_at: datetime
    providers: tuple[ProviderStatus, ...]
    candles: CandleAggregationStatus | None


def _aware(value: object) -> datetime | None:
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value
    return None


def _counter(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def candle_age_reasons(close_time: datetime, now: datetime) -> tuple[ScanReason, ...]:
    age = now - close_time
    if age < timedelta(0):
        return (ScanReason.CANDLE_FROM_FUTURE,)
    if age > timedelta(seconds=MAX_CANDLE_AGE_SECONDS):
        return (ScanReason.CANDLE_TOO_OLD,)
    return ()


def _marker_valid(
    count: int, marker: datetime | None, target: ScanTarget, captured_at: datetime
) -> bool:
    if count == 0:
        return marker is None
    return (
        marker is not None
        and marker <= captured_at
        and target.timeframe.interval_start(marker) == marker
    )


def _integrity_regressed(before: FeedObservation, after: FeedObservation) -> bool:
    for before_count, after_count, before_time, after_time in (
        (
            before.corrections_required,
            after.corrections_required,
            before.latest_correction_open_time,
            after.latest_correction_open_time,
        ),
        (
            before.unverifiable_late_trades,
            after.unverifiable_late_trades,
            before.latest_unverifiable_late_open_time,
            after.latest_unverifiable_late_open_time,
        ),
    ):
        if before_count is None or after_count is None or after_count < before_count:
            return True
        if before_time is not None and (after_time is None or after_time < before_time):
            return True
        if after_count == before_count and after_time != before_time:
            return True
    return False


class IntegrityTracker:
    """Keep process-local high-water observations across scans and result reads."""

    def __init__(self) -> None:
        self._observations: dict[ScanTarget, FeedObservation] = {}
        self._counters: dict[tuple[ScanTarget, str], tuple[datetime, int]] = {}
        self._regressed: set[ScanTarget] = set()

    def assess(
        self, result: MarketScanResult, observation: FeedObservation
    ) -> tuple[ScanReason, ...]:
        target = result.target
        corrections = observation.corrections_required
        unverifiable = observation.unverifiable_late_trades
        reasons: list[ScanReason] = []
        for name, count in (("corrections", corrections), ("unverifiable", unverifiable)):
            if count is None:
                continue
            key = (target, name)
            previous_counter = self._counters.get(key)
            if previous_counter is not None:
                previous_at, previous_count = previous_counter
                if (previous_at <= observation.captured_at and count < previous_count) or (
                    previous_at > observation.captured_at and previous_count < count
                ):
                    self._regressed.add(target)
            if target not in self._regressed and (
                previous_counter is None or observation.captured_at >= previous_counter[0]
            ):
                self._counters[key] = (observation.captured_at, count)
        if (
            corrections is None
            or unverifiable is None
            or not _marker_valid(
                corrections,
                observation.latest_correction_open_time,
                target,
                observation.captured_at,
            )
            or not _marker_valid(
                unverifiable,
                observation.latest_unverifiable_late_open_time,
                target,
                observation.captured_at,
            )
        ):
            reasons.append(ScanReason.CANDLE_INTEGRITY_UNKNOWN)
        else:
            previous = self._observations.get(target)
            if previous is not None:
                # A result read can occur between a scan's two observations.
                before, after = (
                    (previous, observation)
                    if previous.captured_at <= observation.captured_at
                    else (observation, previous)
                )
                if _integrity_regressed(before, after):
                    self._regressed.add(target)
            if target not in self._regressed and (
                previous is None or observation.captured_at >= previous.captured_at
            ):
                self._observations[target] = observation

            if corrections or unverifiable:
                calculation = result.calculation
                start = _aware(calculation.requested_warmup_start) if calculation else None
                if start is None:
                    reasons.append(ScanReason.CANDLE_INTEGRITY_UNKNOWN)
                else:
                    trace_start = result.input_trace.first_open_time if result.input_trace else None
                    if trace_start is not None:
                        start = min(start, trace_start)
                    if (
                        observation.latest_correction_open_time is not None
                        and observation.latest_correction_open_time >= start
                    ):
                        reasons.append(ScanReason.CORRECTIONS_OBSERVED)
                    if (
                        observation.latest_unverifiable_late_open_time is not None
                        and observation.latest_unverifiable_late_open_time >= start
                    ):
                        reasons.append(ScanReason.UNVERIFIABLE_LATE_TRADES)
        if target in self._regressed:
            reasons.append(ScanReason.CANDLE_INTEGRITY_COUNTER_REGRESSED)
        return tuple(reasons)


def expected_interval(
    as_of: datetime, timeframe: TimeFrame, settlement_delay: timedelta
) -> tuple[datetime, datetime]:
    close_time = timeframe.interval_start(as_of - settlement_delay)
    return close_time - timeframe.duration, close_time


def observe_feed(
    target: ScanTarget,
    provider_market: str,
    expected_open: datetime,
    expected_close: datetime,
    snapshot: MarketDataSnapshot,
) -> tuple[FeedObservation, tuple[ScanReason, ...], tuple[ScanReason, ...]]:
    provider = next((item for item in snapshot.providers if item.source == target.source), None)
    market = (
        next((item for item in provider.markets if item.external_id == provider_market), None)
        if provider is not None
        else None
    )
    trades = (
        next((item for item in market.channels if item.channel is MarketDataChannel.TRADES), None)
        if market is not None
        else None
    )
    aggregation = snapshot.candles
    series = (
        next(
            (
                item
                for item in aggregation.series
                if item.instrument_id == target.instrument_id and item.source == target.source
            ),
            None,
        )
        if aggregation is not None
        else None
    )
    frame = (
        next((item for item in series.timeframes if item.timeframe is target.timeframe), None)
        if series is not None
        else None
    )
    gap = (
        next(
            (
                item.reason
                for item in frame.recent_gaps
                if item.open_time <= expected_open and item.close_time >= expected_close
            ),
            None,
        )
        if frame is not None
        else None
    )
    counters = frame.counters if frame is not None else None
    corrections = (
        _counter(counters.corrections_required) if isinstance(counters, TimeFrameCounters) else None
    )
    unverifiable = (
        _counter(counters.unverifiable_late_trades)
        if isinstance(counters, TimeFrameCounters)
        else None
    )
    correction_time = frame.latest_correction_open_time if frame is not None else None
    unverifiable_time = frame.latest_unverifiable_late_open_time if frame is not None else None
    received_at = _aware(trades.last_received_at) if trades is not None else None
    event_at = _aware(trades.last_event_at) if trades is not None else None
    pending = _counter(aggregation.pending_input_events) if aggregation is not None else None
    unhandled = (
        _counter(aggregation.unhandled_dropped_input_events) if aggregation is not None else None
    )
    observation = FeedObservation(
        captured_at=snapshot.captured_at,
        provider_state=provider.state if provider is not None else None,
        connected_since=provider.connected_since if provider is not None else None,
        reconnect_count=provider.reconnect_count if provider is not None else None,
        subscription=market.subscription if market is not None else None,
        provider_instrument_id=market.instrument_id if market is not None else None,
        trade_quality=trades.quality if trades is not None else None,
        trade_last_received_at=received_at,
        trade_last_event_at=event_at,
        stream_state=series.stream_state if series is not None else None,
        coverage_start=series.coverage_start if series is not None else None,
        candle_quality=frame.quality if frame is not None else None,
        last_finalized_open_time=(
            frame.last_finalized.open_time
            if frame is not None and frame.last_finalized is not None
            else None
        ),
        expected_gap=gap,
        persistence_pending=aggregation.persistence.pending if aggregation is not None else None,
        persistence_last_error=(
            aggregation.persistence.last_error if aggregation is not None else None
        ),
        corrections_required=corrections,
        unverifiable_late_trades=unverifiable,
        latest_correction_open_time=_aware(correction_time),
        latest_unverifiable_late_open_time=_aware(unverifiable_time),
        pending_input_events=pending,
        unhandled_dropped_input_events=unhandled,
    )

    reasons: list[ScanReason] = []
    if provider is None:
        reasons.append(ScanReason.PROVIDER_UNAVAILABLE)
    else:
        if provider.state is not ConnectionState.CONNECTED:
            reasons.append(ScanReason.PROVIDER_NOT_CONNECTED)
        if market is None:
            reasons.append(ScanReason.MARKET_NOT_AVAILABLE)
        else:
            if market.instrument_id is not None and market.instrument_id != target.instrument_id:
                reasons.append(ScanReason.MAPPING_MISMATCH)
            elif (
                market.instrument_id is None and market.subscription is SubscriptionState.SUBSCRIBED
            ):
                reasons.append(ScanReason.MAPPING_MISMATCH)
            if market.subscription is not SubscriptionState.SUBSCRIBED:
                reasons.append(ScanReason.MARKET_NOT_SUBSCRIBED)
            if trades is None:
                reasons.append(ScanReason.TRADES_UNAVAILABLE)
            else:
                if trades.quality.status is DataQualityStatus.INVALID:
                    reasons.append(ScanReason.TRADES_INVALID)
                elif trades.quality.status is DataQualityStatus.STALE:
                    reasons.append(ScanReason.TRADES_STALE)
                elif trades.quality.status is DataQualityStatus.MISSING:
                    reasons.append(ScanReason.TRADES_UNAVAILABLE)

                receipt_reason: ScanReason | None = None
                if trades.last_received_at is None:
                    receipt_reason = ScanReason.TRADES_UNAVAILABLE
                elif received_at is None:
                    receipt_reason = ScanReason.TRADES_INVALID
                else:
                    receipt_age = snapshot.captured_at - received_at
                    if receipt_age < timedelta(0):
                        receipt_reason = ScanReason.TRADES_INVALID
                    elif receipt_age > timedelta(seconds=MAX_TRADE_RECEIPT_AGE_SECONDS):
                        receipt_reason = ScanReason.TRADES_STALE
                if receipt_reason is not None and receipt_reason not in reasons:
                    reasons.append(receipt_reason)

                if trades.last_event_at is None:
                    reasons.append(ScanReason.TRADE_TIMESTAMP_MISSING)
                elif event_at is None:
                    reasons.append(ScanReason.TRADE_TIMESTAMP_INVALID)
                else:
                    age = snapshot.captured_at - event_at
                    if age > timedelta(seconds=MAX_TRADE_EVENT_AGE_SECONDS):
                        reasons.append(ScanReason.TRADE_TIMESTAMP_TOO_OLD)
                    elif age < -timedelta(seconds=MAX_TRADE_EVENT_FUTURE_SECONDS):
                        reasons.append(ScanReason.TRADE_TIMESTAMP_FROM_FUTURE)
    if aggregation is None:
        reasons.append(ScanReason.AGGREGATION_UNAVAILABLE)
    else:
        if pending is None or unhandled is None:
            reasons.append(ScanReason.AGGREGATION_INPUT_UNKNOWN)
        else:
            if pending:
                reasons.append(ScanReason.AGGREGATION_INPUT_PENDING)
            if unhandled:
                reasons.append(ScanReason.AGGREGATION_INPUT_DROPPED)
        if series is None:
            reasons.append(ScanReason.SERIES_UNAVAILABLE)
        else:
            if series.stream_state is not TradeStreamState.LIVE or series.coverage_start is None:
                reasons.append(ScanReason.STREAM_NOT_LIVE)
            if frame is None:
                reasons.append(ScanReason.TIMEFRAME_UNAVAILABLE)
            elif frame.quality.status is DataQualityStatus.INVALID:
                reasons.append(ScanReason.CANDLE_QUALITY_INVALID)
            elif frame.quality.status is not DataQualityStatus.CURRENT:
                reasons.append(ScanReason.CANDLE_QUALITY_UNAVAILABLE)
    if (correction_time is not None and _aware(correction_time) is None) or (
        unverifiable_time is not None and _aware(unverifiable_time) is None
    ):
        reasons.append(ScanReason.CANDLE_INTEGRITY_UNKNOWN)

    warnings: list[ScanReason] = []
    if corrections:
        warnings.append(ScanReason.CORRECTIONS_OBSERVED)
    if unverifiable:
        warnings.append(ScanReason.UNVERIFIABLE_LATE_TRADES)
    return observation, tuple(reasons), tuple(warnings)


def feed_changed(before: FeedObservation, after: FeedObservation) -> bool:
    return (
        before.connected_since != after.connected_since
        or before.reconnect_count != after.reconnect_count
        or before.coverage_start != after.coverage_start
    )


def missing_candle_reasons(observation: FeedObservation) -> tuple[ScanReason, ...]:
    reasons = [ScanReason.EXPECTED_CANDLE_MISSING]
    if observation.expected_gap is GapReason.NO_TRADES:
        reasons.append(ScanReason.NO_TRADES)
    elif observation.expected_gap is GapReason.INCOMPLETE:
        reasons.append(ScanReason.INCOMPLETE_COVERAGE)
    return tuple(reasons)


_INVALID_REASONS = frozenset(
    {
        ScanReason.INSTRUMENT_UNKNOWN,
        ScanReason.INSTRUMENT_INACTIVE,
        ScanReason.UNSUPPORTED_MARKET_TYPE,
        ScanReason.MAPPING_MISSING,
        ScanReason.MAPPING_MISMATCH,
        ScanReason.TRADES_INVALID,
        ScanReason.CANDLE_QUALITY_INVALID,
        ScanReason.INVALID_CANDLE_DATA,
    }
)
_ERROR_REASONS = frozenset(
    {
        ScanReason.DATABASE_ERROR,
        ScanReason.UNEXPECTED_ERROR,
        ScanReason.DEADLINE_EXCEEDED,
        ScanReason.SCAN_CANCELLED,
    }
)


def classify(reasons: tuple[ScanReason, ...], snapshot: IndicatorSnapshot | None) -> ScanOutcome:
    if any(reason in _ERROR_REASONS for reason in reasons):
        return ScanOutcome.ERROR
    if any(reason in _INVALID_REASONS for reason in reasons):
        return ScanOutcome.INVALID
    if any(reason is not ScanReason.WARMING_UP for reason in reasons):
        return ScanOutcome.UNAVAILABLE
    if snapshot is None:
        return ScanOutcome.UNAVAILABLE
    return ScanOutcome.READY if snapshot.is_complete else ScanOutcome.WARMING_UP


def describe_metrics(candle: OHLCVCandle, snapshot: IndicatorSnapshot) -> ScanMetrics:
    with localcontext(indicator_context()):
        candle_return = MetricValue(value=(candle.close / candle.open - Decimal(1)) * 100)
        atr = (
            MetricValue(value=None, reason=MetricReason.INSUFFICIENT_HISTORY)
            if snapshot.atr_14 is None
            else MetricValue(value=snapshot.atr_14 / candle.close * 100)
        )
        if snapshot.volume_sma_20 is None:
            relative_volume = MetricValue(value=None, reason=MetricReason.INSUFFICIENT_HISTORY)
        elif snapshot.volume_sma_20 == 0:
            relative_volume = MetricValue(value=None, reason=MetricReason.ZERO_VOLUME_AVERAGE)
        else:
            relative_volume = MetricValue(value=candle.volume / snapshot.volume_sma_20)
    return ScanMetrics(
        candle_return_percent=candle_return, atr_percent=atr, relative_volume=relative_volume
    )
