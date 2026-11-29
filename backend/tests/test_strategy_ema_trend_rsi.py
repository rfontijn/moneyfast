"""Pure tests for the ``ema_trend_rsi`` strategy (no network, database or clock)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators import INDICATOR_FIELDS, IndicatorSnapshot
from app.strategies import (
    EmaTrendRsiConfig,
    EmaTrendRsiStrategy,
    EvaluationStatus,
    Strategy,
    StrategyDirection,
    StrategyEvaluation,
    StrategyInput,
)

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-source"

# Every entry condition passes and no exit condition holds.
BASE_INDICATORS: dict[str, Decimal] = {
    "ema_9": Decimal("104"),
    "ema_20": Decimal("103"),
    "ema_50": Decimal("100"),
    "rsi_14": Decimal("60"),
    "macd_histogram": Decimal("0.5"),
    "volume_sma_20": Decimal("10"),
}
BASE_CLOSE = Decimal("105")
BASE_VOLUME = Decimal("12")

ENTRY_NAMES = (
    "ema_trend",
    "close_above_ema_20",
    "rsi_band",
    "macd_positive",
    "volume_confirmation",
)
EXIT_NAMES = ("ema_9_below_ema_20", "rsi_above_exit", "close_below_ema_50")


def make_candle(
    *,
    close: Decimal = BASE_CLOSE,
    volume: Decimal = BASE_VOLUME,
    timeframe: TimeFrame = TimeFrame.M1,
    **overrides: Any,
) -> OHLCVCandle:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": timeframe,
        "open_time": T0,
        "close_time": T0 + timeframe.duration,
        "open": close,
        "high": close + Decimal("0.5"),
        "low": close - Decimal("0.5"),
        "close": close,
        "volume": volume,
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


def make_snapshot(*, timeframe: TimeFrame = TimeFrame.M1, **overrides: Any) -> IndicatorSnapshot:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": timeframe,
        "source": SOURCE,
        "open_time": T0,
        "close_time": T0 + timeframe.duration,
        "segment_start": T0 - timeframe.duration * 99,
        "bars_in_segment": 100,
        "gap_before": False,
        **BASE_INDICATORS,
    }
    return IndicatorSnapshot(**(values | overrides))


def evaluate(
    *,
    close: Decimal = BASE_CLOSE,
    volume: Decimal = BASE_VOLUME,
    config: EmaTrendRsiConfig | None = None,
    **indicators: Any,
) -> StrategyEvaluation:
    strategy_input = StrategyInput(
        candle=make_candle(close=close, volume=volume),
        indicators=make_snapshot(**indicators),
    )
    return EmaTrendRsiStrategy(config).evaluate(strategy_input)


def failed_entries(result: StrategyEvaluation) -> set[str]:
    return {c.name for c in result.entry_conditions if not c.passed}


def triggered_exits(result: StrategyEvaluation) -> set[str]:
    return {c.name for c in result.exit_conditions if c.passed}


def test_strategy_satisfies_protocol_and_metadata() -> None:
    strategy: Strategy = EmaTrendRsiStrategy()

    assert strategy.strategy_id == "ema_trend_rsi"
    assert strategy.version == "1.0.0"
    assert strategy.supported_timeframes == (TimeFrame.M1,)
    assert set(strategy.required_indicators) <= set(INDICATOR_FIELDS)


def test_all_entry_conditions_pass_gives_long() -> None:
    result = evaluate()

    assert result.status is EvaluationStatus.EVALUATED
    assert result.direction is StrategyDirection.LONG
    assert [c.name for c in result.entry_conditions] == list(ENTRY_NAMES)
    assert [c.name for c in result.exit_conditions] == list(EXIT_NAMES)
    assert failed_entries(result) == set()
    assert result.exit_long is False
    assert result.reasons == ("entry_conditions_met",)
    assert result.instrument_id == BTC
    assert result.source == SOURCE
    assert result.timeframe is TimeFrame.M1
    assert result.candle_open_time == T0
    assert result.candle_close_time == T0 + timedelta(minutes=1)


@pytest.mark.parametrize(
    ("failing", "overrides"),
    [
        ("ema_trend", {"ema_50": Decimal("103.5")}),
        ("close_above_ema_20", {"close": Decimal("102.5")}),
        ("rsi_band", {"rsi_14": Decimal("49.99")}),
        ("rsi_band", {"rsi_14": Decimal("70.01")}),
        ("macd_positive", {"macd_histogram": Decimal("-0.1")}),
        ("volume_confirmation", {"volume": Decimal("9.99")}),
    ],
)
def test_single_failed_entry_gives_none(failing: str, overrides: dict[str, Any]) -> None:
    result = evaluate(**overrides)

    assert result.status is EvaluationStatus.EVALUATED
    assert result.direction is StrategyDirection.NONE
    assert failed_entries(result) == {failing}
    assert f"entry_failed:{failing}" in result.reasons


@pytest.mark.parametrize("rsi", [Decimal("50"), Decimal("70")])
def test_rsi_on_band_boundary_gives_long(rsi: Decimal) -> None:
    assert evaluate(rsi_14=rsi).direction is StrategyDirection.LONG


@pytest.mark.parametrize(
    ("failing", "overrides"),
    [
        ("ema_trend", {"ema_9": Decimal("103")}),
        ("close_above_ema_20", {"close": Decimal("103")}),
        ("macd_positive", {"macd_histogram": Decimal("0")}),
        ("volume_confirmation", {"volume_sma_20": Decimal("0")}),
    ],
)
def test_strict_boundaries_give_none(failing: str, overrides: dict[str, Any]) -> None:
    result = evaluate(**overrides)

    assert result.direction is StrategyDirection.NONE
    assert failed_entries(result) == {failing}


def test_ema_9_equal_to_ema_20_is_not_an_exit() -> None:
    assert triggered_exits(evaluate(ema_9=Decimal("103"))) == set()


def test_volume_exactly_on_threshold_gives_long() -> None:
    assert evaluate(volume=Decimal("10")).direction is StrategyDirection.LONG


def test_volume_threshold_uses_min_relative_volume() -> None:
    config = EmaTrendRsiConfig(min_relative_volume=Decimal("1.5"))

    assert evaluate(volume=Decimal("15"), config=config).direction is StrategyDirection.LONG
    below = evaluate(volume=Decimal("14.99"), config=config)
    assert failed_entries(below) == {"volume_confirmation"}


def test_zero_volume_with_zero_average_is_not_confirmed() -> None:
    result = evaluate(volume=Decimal("0"), volume_sma_20=Decimal("0"))

    assert failed_entries(result) == {"volume_confirmation"}


@pytest.mark.parametrize(
    ("exit_name", "overrides"),
    [
        ("ema_9_below_ema_20", {"ema_9": Decimal("102.5")}),
        ("rsi_above_exit", {"rsi_14": Decimal("75.01")}),
        (
            "close_below_ema_50",
            {
                "close": Decimal("99.5"),
                "ema_9": Decimal("102"),
                "ema_20": Decimal("101"),
                "ema_50": Decimal("100"),
            },
        ),
    ],
)
def test_single_exit_condition_sets_exit_long(exit_name: str, overrides: dict[str, Any]) -> None:
    result = evaluate(**overrides)

    assert result.exit_long is True
    assert triggered_exits(result) == {exit_name}
    assert f"exit_triggered:{exit_name}" in result.reasons
    assert result.direction is StrategyDirection.NONE


def test_no_exit_condition_gives_exit_long_false() -> None:
    result = evaluate()

    assert result.exit_long is False
    assert triggered_exits(result) == set()


def test_rsi_equal_to_exit_rsi_is_not_an_exit() -> None:
    result = evaluate(rsi_14=Decimal("75"))

    assert result.exit_long is False
    assert failed_entries(result) == {"rsi_band"}


@pytest.mark.parametrize("missing", EmaTrendRsiStrategy().required_indicators)
def test_missing_required_indicator_gives_insufficient_data(missing: str) -> None:
    overrides: dict[str, Any] = {missing: None}
    result = evaluate(**overrides)

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.direction is StrategyDirection.NONE
    assert result.exit_long is None
    assert result.entry_conditions == ()
    assert result.exit_conditions == ()
    assert result.reasons == (f"indicator_missing:{missing}",)


def test_all_indicators_missing_lists_every_required_indicator() -> None:
    overrides: dict[str, Any] = dict.fromkeys(BASE_INDICATORS)
    result = evaluate(**overrides)

    assert result.status is EvaluationStatus.INSUFFICIENT_DATA
    assert result.reasons == tuple(
        f"indicator_missing:{name}" for name in EmaTrendRsiStrategy().required_indicators
    )


def test_missing_unused_indicator_does_not_block_evaluation() -> None:
    result = evaluate(atr_14=None, bollinger_upper=None)

    assert result.status is EvaluationStatus.EVALUATED
    assert result.direction is StrategyDirection.LONG


def test_non_final_candle_is_rejected() -> None:
    with pytest.raises(ValidationError, match="finalized"):
        StrategyInput(candle=make_candle(is_final=False), indicators=make_snapshot())


@pytest.mark.parametrize(
    ("field", "snapshot"),
    [
        ("instrument_id", make_snapshot(instrument_id=ETH)),
        ("source", make_snapshot(source="other-source")),
        ("timeframe", make_snapshot(timeframe=TimeFrame.M5, open_time=T0)),
        (
            "open_time",
            make_snapshot(
                open_time=T0 + timedelta(minutes=1), close_time=T0 + timedelta(minutes=2)
            ),
        ),
        ("close_time", make_snapshot(close_time=T0 + timedelta(minutes=2))),
    ],
)
def test_mismatched_candle_and_snapshot_are_rejected(
    field: str, snapshot: IndicatorSnapshot
) -> None:
    with pytest.raises(ValidationError, match=field):
        StrategyInput(candle=make_candle(), indicators=snapshot)


def test_unsupported_timeframe() -> None:
    strategy_input = StrategyInput(
        candle=make_candle(timeframe=TimeFrame.M5),
        indicators=make_snapshot(timeframe=TimeFrame.M5),
    )

    result = EmaTrendRsiStrategy().evaluate(strategy_input)

    assert result.status is EvaluationStatus.UNSUPPORTED_TIMEFRAME
    assert result.direction is StrategyDirection.NONE
    assert result.exit_long is None
    assert result.reasons == ("timeframe_unsupported:5m",)


@pytest.mark.parametrize(
    "values",
    [
        {"rsi_min": Decimal("-1")},
        {"rsi_min": Decimal("70")},
        {"rsi_min": Decimal("71")},
        {"exit_rsi": Decimal("69.99")},
        {"exit_rsi": Decimal("100.01")},
        {"rsi_max": Decimal("101"), "exit_rsi": Decimal("101")},
        {"min_relative_volume": Decimal("0")},
        {"min_relative_volume": Decimal("-1")},
        {"rsi_min": Decimal("NaN")},
        {"rsi_min": 50.0},
    ],
)
def test_invalid_config_is_rejected(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EmaTrendRsiConfig.model_validate(values)


def test_extreme_valid_config_is_accepted() -> None:
    config = EmaTrendRsiConfig(
        rsi_min=Decimal("0"),
        rsi_max=Decimal("100"),
        exit_rsi=Decimal("100"),
        min_relative_volume=Decimal("0.0001"),
    )

    assert config.exit_rsi == Decimal("100")


def test_evaluation_is_deterministic_and_traceable() -> None:
    config = EmaTrendRsiConfig(rsi_max=Decimal("65"))
    strategy = EmaTrendRsiStrategy(config)
    strategy_input = StrategyInput(candle=make_candle(), indicators=make_snapshot())

    first = strategy.evaluate(strategy_input)
    second = strategy.evaluate(strategy_input)

    assert first == second
    assert first.model_dump() == second.model_dump()
    assert first.explanation == second.explanation
    assert first.strategy_id == "ema_trend_rsi"
    assert first.strategy_version == "1.0.0"
    assert first.config == config
    assert first.model_dump()["config"]["rsi_max"] == Decimal("65")
