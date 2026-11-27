"""Indicator results."""

from pydantic import Field

from app.domain.market import TimeFrame
from app.domain.market.values import (
    DataSourceId,
    DomainModel,
    FiniteDecimal,
    InstrumentId,
    UtcDatetime,
)

INDICATOR_FIELDS: tuple[str, ...] = (
    "ema_9",
    "ema_20",
    "ema_50",
    "rsi_14",
    "macd_line",
    "macd_signal",
    "macd_histogram",
    "atr_14",
    "bollinger_upper",
    "bollinger_middle",
    "bollinger_lower",
    "volume_sma_20",
)


class IndicatorSnapshot(DomainModel):
    """Indicator values at the close of one finalized candle.

    ``None`` means the value is not available yet (warm-up); it never means zero.
    Values depend on the history since ``segment_start``: the same candle calculated
    from another start position can differ slightly for recursive indicators.
    """

    instrument_id: InstrumentId
    timeframe: TimeFrame
    source: DataSourceId
    open_time: UtcDatetime
    close_time: UtcDatetime
    # First candle of the contiguous run (no missing intervals) the calculation started at.
    segment_start: UtcDatetime
    bars_in_segment: int = Field(ge=1)
    # True on the first candle after missing intervals; False elsewhere.
    gap_before: bool
    ema_9: FiniteDecimal | None = None
    ema_20: FiniteDecimal | None = None
    ema_50: FiniteDecimal | None = None
    rsi_14: FiniteDecimal | None = None
    macd_line: FiniteDecimal | None = None
    macd_signal: FiniteDecimal | None = None
    macd_histogram: FiniteDecimal | None = None
    atr_14: FiniteDecimal | None = None
    bollinger_upper: FiniteDecimal | None = None
    bollinger_middle: FiniteDecimal | None = None
    bollinger_lower: FiniteDecimal | None = None
    volume_sma_20: FiniteDecimal | None = None

    @property
    def is_complete(self) -> bool:
        return all(getattr(self, name) is not None for name in INDICATOR_FIELDS)


class CandleGap(DomainModel):
    """Missing intervals between two persisted candles; calculations restart after it."""

    timeframe: TimeFrame
    previous_close_time: UtcDatetime
    next_open_time: UtcDatetime
    missing_intervals: int = Field(ge=1)
