"""Indicator calculator and settings tests with hand-computed values (no database)."""

from decimal import Decimal, getcontext, localcontext

import pytest

from app.indicators.calculators import Atr, BollingerBands, Ema, Macd, Rsi, Sma, WilderAverage
from app.indicators.settings import (
    DECIMAL_PRECISION,
    DEFAULT_INDICATOR_SETTINGS,
    IndicatorSettings,
    indicator_context,
)


def d(*values: str | int) -> list[Decimal]:
    return [Decimal(value) for value in values]


def test_sma_needs_a_full_window() -> None:
    sma = Sma(3)

    assert [sma.update(value) for value in d(1, 2, 3, 4)] == [None, None, 2, 3]


def test_ema_is_seeded_with_the_sma_then_smoothed() -> None:
    ema = Ema(3)  # alpha = 0.5

    assert [ema.update(value) for value in d(1, 2, 3, 4, 5)] == [None, None, 2, 3, 4]


def test_ema_first_value_appears_at_its_period() -> None:
    ema = Ema(9)
    values = [ema.update(Decimal(index)) for index in range(1, 11)]

    assert values[:8] == [None] * 8
    assert values[8] == Decimal(5)  # mean of 1..9
    assert values[9] == Decimal("0.2") * 10 + Decimal("0.8") * 5


def test_wilder_average_uses_period_minus_one_weighting() -> None:
    average = WilderAverage(2)

    assert [average.update(value) for value in d(1, 3, 5)] == [None, 2, Decimal("3.5")]


def test_rsi_uses_wilder_averages_of_gains_and_losses() -> None:
    rsi = Rsi(2)

    assert [rsi.update(value) for value in d(1, 2, 3, 2)] == [None, None, 100, 50]


def test_rsi_is_50_when_prices_do_not_move() -> None:
    rsi = Rsi(2)

    assert [rsi.update(value) for value in d(5, 5, 5, 5)] == [None, None, 50, 50]


def test_rsi_is_0_after_only_losses() -> None:
    rsi = Rsi(2)

    assert [rsi.update(value) for value in d(5, 4, 3)] == [None, None, 0]


def test_atr_uses_true_range_from_the_second_candle() -> None:
    atr = Atr(2)
    candles = [d(10, 8, 9), d(11, 9, 10), d(12, 9, 11), d(10, 7, 8)]

    values = [atr.update(high, low, close) for high, low, close in candles]

    # True ranges: 2, 3 (high - low), then 4 (low - previous close).
    assert values == [None, None, Decimal("2.5"), Decimal("3.25")]


def test_atr_is_zero_for_flat_candles() -> None:
    atr = Atr(2)

    assert [atr.update(*d(7, 7, 7)) for _ in range(4)] == [None, None, 0, 0]


def test_bollinger_bands_use_population_standard_deviation() -> None:
    bands = BollingerBands(2, Decimal(2))

    values = [bands.update(value) for value in d(1, 3, 5)]

    assert values == [
        None,
        (Decimal(4), Decimal(2), Decimal(0)),
        (Decimal(6), Decimal(4), Decimal(2)),
    ]


def test_bollinger_bands_collapse_for_flat_prices() -> None:
    bands = BollingerBands(3, Decimal(2))
    price = Decimal("100.123456789012345678")

    values = [bands.update(price) for _ in range(3)]

    assert values[2] == (price, price, price)


def test_macd_uses_independent_emas_and_an_ema_signal() -> None:
    macd = Macd(1, 3, 4)  # EMA(1) is the close itself; EMA(3) alpha 0.5; signal alpha 0.4.

    values = [macd.update(value) for value in d(2, 4, 6, 10, 14, 30, 30)]

    assert values == [
        (None, None, None),
        (None, None, None),
        (2, None, None),
        (3, None, None),
        (Decimal("3.5"), None, None),
        (Decimal("9.75"), Decimal("4.5625"), Decimal("5.1875")),
        (Decimal("4.875"), Decimal("4.6875"), Decimal("0.1875")),
    ]


@pytest.mark.parametrize("factory", [Sma, Ema, WilderAverage, Rsi, Atr])
def test_calculators_reject_non_positive_periods(factory: type) -> None:
    with pytest.raises(ValueError, match="period"):
        factory(0)


def test_calculations_use_their_own_decimal_context() -> None:
    before = getcontext().copy()
    with localcontext() as caller:
        caller.prec = 6
        ema = Ema(20)
        low_precision = [ema.update(Decimal(index)) for index in range(1, 30)]
    reference = Ema(20)
    expected = [reference.update(Decimal(index)) for index in range(1, 30)]

    assert low_precision == expected
    assert expected[-1] is not None
    assert len(expected[-1].as_tuple().digits) == DECIMAL_PRECISION
    after = getcontext()
    assert (after.prec, after.rounding, after.traps) == (before.prec, before.rounding, before.traps)


def test_indicator_context() -> None:
    context = indicator_context()

    assert (context.prec, context.rounding) == (34, "ROUND_HALF_EVEN")


def test_default_settings() -> None:
    settings = DEFAULT_INDICATOR_SETTINGS

    assert (settings.ema_fast, settings.ema_medium, settings.ema_slow) == (9, 20, 50)
    assert (settings.macd_fast, settings.macd_slow, settings.macd_signal) == (12, 26, 9)
    assert (settings.rsi_period, settings.atr_period) == (14, 14)
    assert (settings.bollinger_period, settings.bollinger_std_devs) == (20, Decimal(2))
    assert (settings.volume_sma_period, settings.warmup_intervals) == (20, 250)
    assert settings.bars_until_complete == 50


@pytest.mark.parametrize(
    "overrides",
    [
        {"ema_fast": 0},
        {"rsi_period": -1},
        {"macd_fast": 26},
        {"bollinger_std_devs": Decimal(0)},
        {"bollinger_std_devs": Decimal("NaN")},
        {"warmup_intervals": -1},
    ],
)
def test_invalid_settings_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        IndicatorSettings(**overrides)  # type: ignore[arg-type]
