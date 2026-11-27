"""Pure indicator engine tests (no database).

Reference values come from an independent exact ``Fraction`` implementation of the same
formulas; Bollinger Bands use a 60-digit Decimal square root.
"""

import ast
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, getcontext, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators import (
    INDICATOR_FIELDS,
    IndicatorInputError,
    IndicatorSnapshot,
    compute_snapshots,
)

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-source"
ORACLE_TOLERANCE = Fraction(1, 10**25)


def candle_at(
    index: int,
    close: Decimal,
    *,
    timeframe: TimeFrame = TimeFrame.M1,
    spread: Decimal = Decimal("0.5"),
    volume: Decimal = Decimal("10"),
    **overrides: Any,
) -> OHLCVCandle:
    open_time = T0 + timeframe.duration * index
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": timeframe,
        "open_time": open_time,
        "close_time": open_time + timeframe.duration,
        "open": close,
        "high": close + spread,
        "low": close - spread,
        "close": close,
        "volume": volume,
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


def random_candles(
    count: int,
    *,
    seed: int = 7,
    timeframe: TimeFrame = TimeFrame.M1,
    first_index: int = 0,
) -> list[OHLCVCandle]:
    rng = random.Random(seed)
    price = Decimal("30000")
    candles: list[OHLCVCandle] = []
    for offset in range(count):
        open_price = price
        close = (open_price + Decimal(rng.randint(-5_000_000, 5_000_000)) / 10**4).quantize(
            Decimal("0.00000001")
        )
        high = max(open_price, close) + Decimal(rng.randint(0, 2_000_000)) / 10**6
        low = min(open_price, close) - Decimal(rng.randint(0, 2_000_000)) / 10**6
        volume = Decimal(rng.randint(0, 10**12)) / 10**8
        candles.append(
            candle_at(
                first_index + offset,
                close,
                timeframe=timeframe,
                open=open_price,
                high=high,
                low=low,
                volume=volume,
            )
        )
        price = close
    return candles


# --- Exact reference implementation ---------------------------------------------------------

Series = list[Fraction | None]


def total(values: Sequence[Fraction]) -> Fraction:
    return sum(values, Fraction(0))


def ref_sma(values: Sequence[Fraction], period: int) -> Series:
    return [
        None if index < period - 1 else total(values[index - period + 1 : index + 1]) / period
        for index in range(len(values))
    ]


def _recursive(values: Sequence[Fraction], period: int, alpha: Fraction) -> Series:
    result: Series = []
    current: Fraction | None = None
    for index, value in enumerate(values):
        if index == period - 1:
            current = total(values[:period]) / period
        elif current is not None:
            current = alpha * value + (1 - alpha) * current
        result.append(current)
    return result


def ref_ema(values: Sequence[Fraction], period: int) -> Series:
    return _recursive(values, period, Fraction(2, period + 1))


def ref_wilder(values: Sequence[Fraction], period: int) -> Series:
    return _recursive(values, period, Fraction(1, period))


def ref_rsi(closes: Sequence[Fraction], period: int) -> Series:
    changes = [b - a for a, b in zip(closes, closes[1:], strict=False)]
    gains = ref_wilder([max(change, Fraction(0)) for change in changes], period)
    losses = ref_wilder([max(-change, Fraction(0)) for change in changes], period)
    result: Series = [None]
    for gain, loss in zip(gains, losses, strict=True):
        if gain is None or loss is None:
            result.append(None)
        elif gain + loss == 0:
            result.append(Fraction(50))
        else:
            result.append(100 * gain / (gain + loss))
    return result


def ref_atr(
    highs: Sequence[Fraction], lows: Sequence[Fraction], closes: Sequence[Fraction], period: int
) -> Series:
    true_ranges = [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(1, len(closes))
    ]
    return [None, *ref_wilder(true_ranges, period)]


def ref_macd(
    closes: Sequence[Fraction], fast: int, slow: int, signal: int
) -> tuple[Series, Series, Series]:
    fast_ema, slow_ema = ref_ema(closes, fast), ref_ema(closes, slow)
    lines: Series = [
        None if a is None or b is None else a - b for a, b in zip(fast_ema, slow_ema, strict=True)
    ]
    first = slow - 1
    prefix: Series = [None] * first
    signals: Series = prefix + ref_ema([line for line in lines[first:] if line is not None], signal)
    histograms: Series = [
        None if line is None or sig is None else line - sig
        for line, sig in zip(lines, signals, strict=True)
    ]
    return lines, signals, histograms


def ref_bollinger(
    closes: Sequence[Fraction], period: int, std_devs: int
) -> tuple[list[Decimal | None], list[Decimal | None], list[Decimal | None]]:
    upper: list[Decimal | None] = []
    middle: list[Decimal | None] = []
    lower: list[Decimal | None] = []
    for index in range(len(closes)):
        if index < period - 1:
            upper.append(None)
            middle.append(None)
            lower.append(None)
            continue
        window = closes[index - period + 1 : index + 1]
        mean = total(window) / period
        variance = total([(value - mean) ** 2 for value in window]) / period
        with localcontext() as context:
            context.prec = 60
            mean_decimal = Decimal(mean.numerator) / Decimal(mean.denominator)
            width = std_devs * (Decimal(variance.numerator) / Decimal(variance.denominator)).sqrt()
            upper.append(mean_decimal + width)
            middle.append(mean_decimal)
            lower.append(mean_decimal - width)
    return upper, middle, lower


def reference_series(candles: Sequence[OHLCVCandle]) -> dict[str, list[Any]]:
    closes = [Fraction(candle.close) for candle in candles]
    highs = [Fraction(candle.high) for candle in candles]
    lows = [Fraction(candle.low) for candle in candles]
    volumes = [Fraction(candle.volume) for candle in candles]
    line, signal, histogram = ref_macd(closes, 12, 26, 9)
    upper, middle, lower = ref_bollinger(closes, 20, 2)
    return {
        "ema_9": ref_ema(closes, 9),
        "ema_20": ref_ema(closes, 20),
        "ema_50": ref_ema(closes, 50),
        "rsi_14": ref_rsi(closes, 14),
        "macd_line": line,
        "macd_signal": signal,
        "macd_histogram": histogram,
        "atr_14": ref_atr(highs, lows, closes, 14),
        "bollinger_upper": upper,
        "bollinger_middle": middle,
        "bollinger_lower": lower,
        "volume_sma_20": ref_sma(volumes, 20),
    }


def assert_matches_reference(
    snapshots: Sequence[IndicatorSnapshot], candles: Sequence[OHLCVCandle]
) -> None:
    reference = reference_series(candles)
    for name in INDICATOR_FIELDS:
        for index, snapshot in enumerate(snapshots):
            actual, expected = getattr(snapshot, name), reference[name][index]
            if expected is None:
                assert actual is None, (name, index)
                continue
            assert isinstance(actual, Decimal), (name, index)
            difference = abs(Fraction(actual) - Fraction(expected))
            assert difference < ORACLE_TOLERANCE, (name, index, actual, expected)


# --- Reference values -----------------------------------------------------------------------


@pytest.mark.parametrize("timeframe", [TimeFrame.M1, TimeFrame.M5])
def test_every_indicator_matches_the_exact_reference(timeframe: TimeFrame) -> None:
    candles = random_candles(300, timeframe=timeframe)

    result = compute_snapshots(candles)

    assert len(result.snapshots) == 300
    assert result.gaps == ()
    assert_matches_reference(result.snapshots, candles)
    assert all(snapshot.timeframe is timeframe for snapshot in result.snapshots)


def test_values_keep_full_decimal_precision() -> None:
    closes = [Decimal(f"0.{index:018d}") + 1 for index in range(1, 21)]
    candles = [candle_at(i, close, spread=Decimal(0)) for i, close in enumerate(closes)]

    last = compute_snapshots(candles).snapshots[-1]

    assert last.bollinger_middle == sum(closes) / 20
    assert last.bollinger_middle == Decimal("1.0000000000000000105")
    assert last.volume_sma_20 == Decimal(10)


# --- Warm-up and partial snapshots ----------------------------------------------------------

FIRST_VALUE_BAR = {
    "ema_9": 9,
    "ema_20": 20,
    "ema_50": 50,
    "rsi_14": 15,
    "macd_line": 26,
    "macd_signal": 34,
    "macd_histogram": 34,
    "atr_14": 15,
    "bollinger_upper": 20,
    "bollinger_middle": 20,
    "bollinger_lower": 20,
    "volume_sma_20": 20,
}


def test_warm_up_returns_none_until_each_indicator_has_enough_history() -> None:
    snapshots = compute_snapshots(random_candles(60)).snapshots

    for name, bar in FIRST_VALUE_BAR.items():
        values = [getattr(snapshot, name) for snapshot in snapshots]
        assert values[: bar - 1] == [None] * (bar - 1), name
        assert all(value is not None for value in values[bar - 1 :]), name
    assert [snapshot.is_complete for snapshot in snapshots].index(True) == 49


def test_partial_snapshots_hold_available_values_only() -> None:
    snapshot = compute_snapshots(random_candles(20)).snapshots[-1]

    available = {name for name in INDICATOR_FIELDS if getattr(snapshot, name) is not None}

    assert available == {
        "ema_9",
        "ema_20",
        "rsi_14",
        "atr_14",
        "bollinger_upper",
        "bollinger_middle",
        "bollinger_lower",
        "volume_sma_20",
    }
    assert not snapshot.is_complete


def test_empty_input_returns_no_snapshots() -> None:
    result = compute_snapshots([])

    assert (result.snapshots, result.gaps) == ((), ())


def test_insufficient_history_is_none_never_zero() -> None:
    snapshots = compute_snapshots(random_candles(5)).snapshots

    assert len(snapshots) == 5
    assert all(getattr(s, name) is None for s in snapshots for name in INDICATOR_FIELDS)
    assert [s.bars_in_segment for s in snapshots] == [1, 2, 3, 4, 5]


def test_flat_prices_and_zero_volume() -> None:
    candles = [candle_at(i, Decimal(100), spread=Decimal(0), volume=Decimal(0)) for i in range(60)]

    last = compute_snapshots(candles).snapshots[-1]

    assert last.rsi_14 == 50
    assert last.atr_14 == 0
    assert last.macd_line == last.macd_signal == last.macd_histogram == 0
    assert last.bollinger_upper == last.bollinger_middle == last.bollinger_lower == 100
    assert last.volume_sma_20 == 0
    assert last.is_complete


# --- Validation -----------------------------------------------------------------------------


def test_open_candles_are_rejected_not_skipped() -> None:
    candles = random_candles(10)
    candles[4] = candles[4].model_copy(update={"is_final": False})

    with pytest.raises(IndicatorInputError, match="not finalized"):
        compute_snapshots(candles)


def test_duplicate_candles_are_rejected() -> None:
    candles = random_candles(10)

    with pytest.raises(IndicatorInputError, match="Duplicate"):
        compute_snapshots([*candles, candles[3]])


@pytest.mark.parametrize(
    "update",
    [{"instrument_id": ETH}, {"source": "other-source"}],
)
def test_mixed_series_are_rejected(update: dict[str, Any]) -> None:
    candles = random_candles(10)
    candles[5] = candles[5].model_copy(update=update)

    with pytest.raises(IndicatorInputError, match="share one"):
        compute_snapshots(candles)


def test_mixed_timeframes_are_rejected() -> None:
    candles = [*random_candles(3), *random_candles(3, timeframe=TimeFrame.M5, first_index=10)]

    with pytest.raises(IndicatorInputError, match="share one"):
        compute_snapshots(candles)


def test_misaligned_candles_are_rejected() -> None:
    open_time = T0 + timedelta(minutes=3)
    candle = candle_at(0, Decimal(100), timeframe=TimeFrame.M5).model_copy(
        update={"open_time": open_time, "close_time": open_time + timedelta(minutes=5)}
    )

    with pytest.raises(IndicatorInputError, match="not aligned to 5m"):
        compute_snapshots([candle])


def test_out_of_order_input_is_sorted_by_open_time() -> None:
    candles = random_candles(80)
    shuffled = candles[:]
    random.Random(3).shuffle(shuffled)

    assert compute_snapshots(shuffled) == compute_snapshots(candles)


# --- Gaps -----------------------------------------------------------------------------------


def test_gap_resets_every_indicator_and_warms_up_again() -> None:
    before = random_candles(60)
    after = random_candles(60, seed=11, first_index=70)

    result = compute_snapshots([*before, *after])

    assert len(result.gaps) == 1
    gap = result.gaps[0]
    assert (gap.previous_close_time, gap.next_open_time) == (
        T0 + timedelta(minutes=60),
        T0 + timedelta(minutes=70),
    )
    assert gap.missing_intervals == 10
    first_after = result.snapshots[60]
    assert first_after.gap_before
    assert first_after.bars_in_segment == 1
    assert first_after.segment_start == T0 + timedelta(minutes=70)
    assert all(getattr(first_after, name) is None for name in INDICATOR_FIELDS)
    assert [s.gap_before for s in result.snapshots].count(True) == 1
    assert result.snapshots[:60] == compute_snapshots(before).snapshots
    # Only the gap flag differs from calculating the second segment on its own.
    assert [s.model_copy(update={"gap_before": False}) for s in result.snapshots[60:]] == list(
        compute_snapshots(after).snapshots
    )
    assert_matches_reference(result.snapshots[60:], after)


def test_gaps_are_measured_in_timeframe_intervals() -> None:
    candles = random_candles(30, timeframe=TimeFrame.M5)
    later = random_candles(5, timeframe=TimeFrame.M5, first_index=32)

    result = compute_snapshots([*candles, *later])

    assert [gap.missing_intervals for gap in result.gaps] == [2]
    assert result.gaps[0].next_open_time == T0 + timedelta(minutes=160)
    assert len(result.snapshots) == 35


def test_no_synthetic_candles_are_created() -> None:
    candles = [*random_candles(5), *random_candles(5, first_index=8)]

    snapshots = compute_snapshots(candles).snapshots

    assert [s.open_time for s in snapshots] == [c.open_time for c in candles]


# --- Determinism, look-ahead and time zones --------------------------------------------------


def test_results_are_deterministic() -> None:
    candles = random_candles(120)

    assert compute_snapshots(candles) == compute_snapshots(tuple(candles))


def test_no_look_ahead() -> None:
    candles = random_candles(120)
    full = compute_snapshots(candles).snapshots

    for cut in (1, 30, 51, 119):
        assert compute_snapshots(candles[:cut]).snapshots == full[:cut]


def test_timestamps_are_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    candles = random_candles(30)
    shifted = [
        OHLCVCandle(
            **(
                candle.model_dump()
                | {
                    "open_time": candle.open_time.astimezone(plus_two),
                    "close_time": candle.close_time.astimezone(plus_two),
                }
            )
        )
        for candle in candles
    ]

    snapshots = compute_snapshots(shifted).snapshots

    assert snapshots == compute_snapshots(candles).snapshots
    assert all(s.open_time.utcoffset() == timedelta(0) for s in snapshots)
    assert all(s.segment_start.tzinfo is not None for s in snapshots)


def test_global_decimal_context_is_untouched() -> None:
    before = getcontext().copy()

    compute_snapshots(random_candles(60))

    after = getcontext()
    assert (after.prec, after.rounding, after.traps) == (before.prec, before.rounding, before.traps)


# --- Purity -----------------------------------------------------------------------------------

PURE_MODULES = ("settings.py", "models.py", "calculators.py", "engine.py", "__init__.py")
FORBIDDEN_IMPORTS = (
    "fastapi",
    "sqlalchemy",
    "asyncpg",
    "app.infrastructure",
    "app.market_data",
    "app.api",
    "app.core",
    "app.indicators.service",
)


@pytest.mark.parametrize("module", PURE_MODULES)
def test_calculation_library_has_no_infrastructure_imports(module: str) -> None:
    path = Path(__file__).parents[1] / "app" / "indicators" / module
    imported: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    forbidden = {
        name
        for name in imported
        for prefix in FORBIDDEN_IMPORTS
        if name == prefix or name.startswith(f"{prefix}.")
    }
    assert not forbidden
