"""Pure indicator engine: validates finalized candles, detects gaps and computes snapshots.

No database, HTTP or provider dependencies. Indicators reset after every gap and warm
up again from the first candle after it. Results for a candle depend on where its
contiguous segment starts in the given input, so the same candle can differ slightly for
recursive indicators when it is calculated from a different history.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.domain.market import OHLCVCandle
from app.indicators.calculators import Atr, BollingerBands, Ema, Macd, Rsi, Sma
from app.indicators.models import CandleGap, IndicatorSnapshot
from app.indicators.settings import DEFAULT_INDICATOR_SETTINGS, IndicatorSettings


class IndicatorInputError(ValueError):
    """The candles cannot be used for indicator calculation."""


@dataclass(frozen=True, slots=True)
class IndicatorResult:
    snapshots: tuple[IndicatorSnapshot, ...]
    gaps: tuple[CandleGap, ...]


class _SegmentCalculators:
    """Fresh calculators for one contiguous segment."""

    def __init__(self, settings: IndicatorSettings) -> None:
        self.ema_fast = Ema(settings.ema_fast)
        self.ema_medium = Ema(settings.ema_medium)
        self.ema_slow = Ema(settings.ema_slow)
        self.rsi = Rsi(settings.rsi_period)
        self.macd = Macd(settings.macd_fast, settings.macd_slow, settings.macd_signal)
        self.atr = Atr(settings.atr_period)
        self.bollinger = BollingerBands(settings.bollinger_period, settings.bollinger_std_devs)
        self.volume_sma = Sma(settings.volume_sma_period)

    def update(self, candle: OHLCVCandle) -> dict[str, Decimal | None]:
        line, signal, histogram = self.macd.update(candle.close)
        bands = self.bollinger.update(candle.close)
        upper, middle, lower = bands if bands is not None else (None, None, None)
        return {
            "ema_9": self.ema_fast.update(candle.close),
            "ema_20": self.ema_medium.update(candle.close),
            "ema_50": self.ema_slow.update(candle.close),
            "rsi_14": self.rsi.update(candle.close),
            "macd_line": line,
            "macd_signal": signal,
            "macd_histogram": histogram,
            "atr_14": self.atr.update(candle.high, candle.low, candle.close),
            "bollinger_upper": upper,
            "bollinger_middle": middle,
            "bollinger_lower": lower,
            "volume_sma_20": self.volume_sma.update(candle.volume),
        }


def validate_candles(candles: Iterable[OHLCVCandle]) -> tuple[OHLCVCandle, ...]:
    """Return the candles sorted by open time, or raise ``IndicatorInputError``.

    Rejects open (non-finalized) candles, mixed series, duplicates and candles that are
    not aligned to their timeframe. Nothing is skipped silently.
    """
    ordered = tuple(sorted(candles, key=lambda candle: candle.open_time))
    if not ordered:
        return ordered
    first = ordered[0]
    previous: OHLCVCandle | None = None
    for candle in ordered:
        if not candle.is_final:
            raise IndicatorInputError(f"Candle at {candle.open_time.isoformat()} is not finalized")
        if (candle.instrument_id, candle.timeframe, candle.source) != (
            first.instrument_id,
            first.timeframe,
            first.source,
        ):
            raise IndicatorInputError("Candles must share one instrument, timeframe and source")
        if candle.timeframe.interval_start(candle.open_time) != candle.open_time:
            raise IndicatorInputError(
                f"Candle at {candle.open_time.isoformat()} is not aligned to"
                f" {candle.timeframe.value}"
            )
        if previous is not None and previous.open_time == candle.open_time:
            raise IndicatorInputError(f"Duplicate candle at {candle.open_time.isoformat()}")
        previous = candle
    return ordered


def compute_snapshots(
    candles: Iterable[OHLCVCandle], settings: IndicatorSettings = DEFAULT_INDICATOR_SETTINGS
) -> IndicatorResult:
    """One snapshot per candle, using only that candle and earlier candles of its segment."""
    ordered = validate_candles(candles)
    snapshots: list[IndicatorSnapshot] = []
    gaps: list[CandleGap] = []
    calculators = _SegmentCalculators(settings)
    previous: OHLCVCandle | None = None
    segment_start = datetime.min.replace(tzinfo=UTC)
    bars = 0
    for candle in ordered:
        gap_before = previous is not None and candle.open_time > previous.close_time
        if previous is None:
            segment_start = candle.open_time
        elif gap_before:
            gaps.append(
                CandleGap(
                    timeframe=candle.timeframe,
                    previous_close_time=previous.close_time,
                    next_open_time=candle.open_time,
                    missing_intervals=(candle.open_time - previous.close_time)
                    // candle.timeframe.duration,
                )
            )
            calculators = _SegmentCalculators(settings)
            segment_start = candle.open_time
            bars = 0
        bars += 1
        values: dict[str, Any] = calculators.update(candle)
        snapshots.append(
            IndicatorSnapshot(
                instrument_id=candle.instrument_id,
                timeframe=candle.timeframe,
                source=candle.source,
                open_time=candle.open_time,
                close_time=candle.close_time,
                segment_start=segment_start,
                bars_in_segment=bars,
                gap_before=gap_before,
                **values,
            )
        )
        previous = candle
    return IndicatorResult(snapshots=tuple(snapshots), gaps=tuple(gaps))
