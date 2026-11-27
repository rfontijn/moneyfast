"""Incremental indicator calculators over finalized candle values.

Every calculator consumes one value (or candle) per bar, in chronological order, and
returns ``None`` until it has enough history. All arithmetic uses ``indicator_context()``.
Recursive calculators (EMA, Wilder averages and everything built on them) depend on the
first bar they were fed; window calculators (SMA, Bollinger Bands) depend only on the
values inside their window.
"""

from collections import deque
from decimal import Decimal, localcontext

from app.indicators.settings import indicator_context

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_FIFTY = Decimal(50)


def _require_period(period: int) -> None:
    if type(period) is not int or period < 1:
        raise ValueError("period must be a positive integer")


class Sma:
    """Arithmetic mean of the last ``period`` values, recomputed from the window each bar."""

    def __init__(self, period: int) -> None:
        _require_period(period)
        self.period = period
        self._window: deque[Decimal] = deque(maxlen=period)

    def update(self, value: Decimal) -> Decimal | None:
        self._window.append(value)
        if len(self._window) < self.period:
            return None
        with localcontext(indicator_context()):
            return sum(self._window, _ZERO) / self.period


class Ema:
    """EMA seeded with the SMA of the first ``period`` values, then
    ``alpha * value + (1 - alpha) * previous`` with ``alpha = 2 / (period + 1)``."""

    def __init__(self, period: int) -> None:
        _require_period(period)
        self.period = period
        with localcontext(indicator_context()):
            self._alpha = Decimal(2) / Decimal(period + 1)
            self._retain = Decimal(1) - self._alpha
        self._seed: list[Decimal] = []
        self.value: Decimal | None = None

    def update(self, value: Decimal) -> Decimal | None:
        with localcontext(indicator_context()):
            if self.value is None:
                self._seed.append(value)
                if len(self._seed) == self.period:
                    self.value = sum(self._seed, _ZERO) / self.period
                    self._seed.clear()
            else:
                self.value = self._alpha * value + self._retain * self.value
        return self.value


class WilderAverage:
    """Wilder smoothing: mean of the first ``period`` values, then
    ``(previous * (period - 1) + value) / period``."""

    def __init__(self, period: int) -> None:
        _require_period(period)
        self.period = period
        self._seed: list[Decimal] = []
        self.value: Decimal | None = None

    def update(self, value: Decimal) -> Decimal | None:
        with localcontext(indicator_context()):
            if self.value is None:
                self._seed.append(value)
                if len(self._seed) == self.period:
                    self.value = sum(self._seed, _ZERO) / self.period
                    self._seed.clear()
            else:
                self.value = (self.value * (self.period - 1) + value) / self.period
        return self.value


class Rsi:
    """Wilder RSI over close-to-close changes; 50 when average gain and loss are both zero.

    The first close only sets the reference, so the first value appears at bar ``period + 1``.
    """

    def __init__(self, period: int) -> None:
        self._gain = WilderAverage(period)
        self._loss = WilderAverage(period)
        self._previous_close: Decimal | None = None

    def update(self, close: Decimal) -> Decimal | None:
        previous, self._previous_close = self._previous_close, close
        if previous is None:
            return None
        with localcontext(indicator_context()):
            change = close - previous
            gain = self._gain.update(change if change > 0 else _ZERO)
            loss = self._loss.update(-change if change < 0 else _ZERO)
            if gain is None or loss is None:
                return None
            total = gain + loss
            if total == 0:
                return _FIFTY
            return _HUNDRED * gain / total


class Macd:
    """MACD line ``EMA(fast) - EMA(slow)`` with independently seeded EMAs, signal line
    ``EMA(signal)`` of the MACD line (seeded with the SMA of its first values) and
    histogram ``line - signal``."""

    def __init__(self, fast: int, slow: int, signal: int) -> None:
        if fast >= slow:
            raise ValueError("fast period must be shorter than slow period")
        self._fast = Ema(fast)
        self._slow = Ema(slow)
        self._signal = Ema(signal)

    def update(self, close: Decimal) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        fast = self._fast.update(close)
        slow = self._slow.update(close)
        if fast is None or slow is None:
            return None, None, None
        with localcontext(indicator_context()):
            line = fast - slow
            signal = self._signal.update(line)
            if signal is None:
                return line, None, None
            return line, signal, line - signal


class Atr:
    """Wilder-smoothed true range; the first candle only sets the previous close."""

    def __init__(self, period: int) -> None:
        self._average = WilderAverage(period)
        self._previous_close: Decimal | None = None

    def update(self, high: Decimal, low: Decimal, close: Decimal) -> Decimal | None:
        previous, self._previous_close = self._previous_close, close
        if previous is None:
            return None
        with localcontext(indicator_context()):
            true_range = max(high - low, abs(high - previous), abs(low - previous))
            return self._average.update(true_range)


class BollingerBands:
    """SMA middle band and ``middle +/- std_devs * sigma`` with the population standard
    deviation (divided by ``period``) of the same window."""

    def __init__(self, period: int, std_devs: Decimal) -> None:
        _require_period(period)
        self.period = period
        self.std_devs = std_devs
        self._window: deque[Decimal] = deque(maxlen=period)

    def update(self, close: Decimal) -> tuple[Decimal, Decimal, Decimal] | None:
        self._window.append(close)
        if len(self._window) < self.period:
            return None
        with localcontext(indicator_context()):
            middle = sum(self._window, _ZERO) / self.period
            variance = sum(((value - middle) ** 2 for value in self._window), _ZERO) / self.period
            width = self.std_devs * variance.sqrt()
            return middle + width, middle, middle - width
