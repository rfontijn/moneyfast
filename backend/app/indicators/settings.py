"""Indicator parameters and the decimal arithmetic context."""

from dataclasses import dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)

DECIMAL_PRECISION = 34
# Bounded history fetched before a requested range so recursive indicators can converge.
WARMUP_INTERVALS = 250


def indicator_context() -> Context:
    """Fresh decimal context for all indicator arithmetic; the caller's context is untouched."""
    return Context(
        prec=DECIMAL_PRECISION,
        rounding=ROUND_HALF_EVEN,
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )


@dataclass(frozen=True, slots=True)
class IndicatorSettings:
    """Indicator periods. Snapshot field names (``ema_9`` ...) refer to the default periods."""

    ema_fast: int = 9
    ema_medium: int = 20
    ema_slow: int = 50
    rsi_period: int = 14
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    atr_period: int = 14
    bollinger_period: int = 20
    bollinger_std_devs: Decimal = Decimal(2)
    volume_sma_period: int = 20
    warmup_intervals: int = WARMUP_INTERVALS

    def __post_init__(self) -> None:
        periods = (
            self.ema_fast,
            self.ema_medium,
            self.ema_slow,
            self.rsi_period,
            self.macd_fast,
            self.macd_slow,
            self.macd_signal,
            self.atr_period,
            self.bollinger_period,
            self.volume_sma_period,
        )
        if any(type(period) is not int or period < 1 for period in periods):
            raise ValueError("indicator periods must be positive integers")
        if self.macd_fast >= self.macd_slow:
            raise ValueError("macd_fast must be shorter than macd_slow")
        if not isinstance(self.bollinger_std_devs, Decimal) or not (
            self.bollinger_std_devs.is_finite() and self.bollinger_std_devs > 0
        ):
            raise ValueError("bollinger_std_devs must be a positive finite Decimal")
        if type(self.warmup_intervals) is not int or self.warmup_intervals < 0:
            raise ValueError("warmup_intervals must be a non-negative integer")

    @property
    def bars_until_complete(self) -> int:
        """Bars in a contiguous segment before every indicator has a value."""
        return max(
            self.ema_fast,
            self.ema_medium,
            self.ema_slow,
            self.rsi_period + 1,
            self.macd_slow + self.macd_signal - 1,
            self.atr_period + 1,
            self.bollinger_period,
            self.volume_sma_period,
        )


DEFAULT_INDICATOR_SETTINGS = IndicatorSettings()
