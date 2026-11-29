"""Pure signal engine tests (no network, database or clock)."""

from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators import IndicatorSnapshot
from app.signals import (
    SUPPORTING_INDICATORS,
    ScoreComponents,
    Signal,
    SignalConfig,
    SignalEngine,
    SignalOutcome,
    SignalStatus,
    compute_score_components,
    compute_technical_score,
)
from app.strategies import (
    EmaTrendRsiConfig,
    EmaTrendRsiStrategy,
    StrategyDirection,
    StrategyInput,
)

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-source"

# ema_trend_rsi gives LONG for these values; atr_14 is used only by the signal engine.
BASE_INDICATORS: dict[str, Decimal] = {
    "ema_9": Decimal("104"),
    "ema_20": Decimal("103"),
    "ema_50": Decimal("100"),
    "rsi_14": Decimal("60"),
    "macd_histogram": Decimal("0.5"),
    "volume_sma_20": Decimal("10"),
    "atr_14": Decimal("2"),
}
BASE_CLOSE = Decimal("105")
BASE_VOLUME = Decimal("12")


def make_input(
    *,
    close: Decimal = BASE_CLOSE,
    volume: Decimal = BASE_VOLUME,
    timeframe: TimeFrame = TimeFrame.M1,
    open_time: datetime = T0,
    instrument_id: InstrumentId = BTC,
    source: str = SOURCE,
    **indicators: Any,
) -> StrategyInput:
    close_time = open_time + timeframe.duration
    candle = OHLCVCandle(
        instrument_id=instrument_id,
        timeframe=timeframe,
        open_time=open_time,
        close_time=close_time,
        open=close,
        high=close + Decimal("0.5"),
        low=close - Decimal("0.5"),
        close=close,
        volume=volume,
        is_final=True,
        source=source,
    )
    values: dict[str, Any] = {
        "instrument_id": instrument_id,
        "timeframe": timeframe,
        "source": source,
        "open_time": open_time,
        "close_time": close_time,
        "segment_start": open_time - timeframe.duration * 99,
        "bars_in_segment": 100,
        "gap_before": False,
        **BASE_INDICATORS,
    }
    snapshot = IndicatorSnapshot(**(values | indicators))
    return StrategyInput(candle=candle, indicators=snapshot)


def generate(config: SignalConfig | None = None, **overrides: Any) -> SignalOutcome:
    strategy_input = make_input(**overrides)
    evaluation = EmaTrendRsiStrategy().evaluate(strategy_input)
    return SignalEngine(config).generate(strategy_input, evaluation)


def signal_of(outcome: SignalOutcome) -> Signal:
    assert outcome.signal is not None
    return outcome.signal


def test_long_evaluation_gives_exact_signal() -> None:
    outcome = generate()

    assert outcome.status is SignalStatus.SIGNAL
    assert outcome.reasons == ("signal_generated",)
    signal = signal_of(outcome)
    assert signal.direction is StrategyDirection.LONG
    assert signal.reference_entry_price == Decimal("105")
    assert signal.risk_per_unit == Decimal("3.0")
    assert signal.stop_loss == Decimal("102.0")
    assert signal.take_profit == Decimal("111.00")
    assert signal.score_components == ScoreComponents(
        trend=Decimal("1"), volume=Decimal("0.6"), rsi=Decimal("1")
    )
    # (1 + 0.6 + 1) / 3 * 100 = 86.67, rounded half-even to 87.
    assert signal.technical_score == Decimal("87")
    assert signal.signal_time == T0 + timedelta(minutes=1)
    assert signal.supporting_indicators == tuple(
        (name, BASE_INDICATORS[name]) for name in SUPPORTING_INDICATORS
    )
    assert signal.signal_config == SignalConfig()


def test_signal_config_sets_levels() -> None:
    config = SignalConfig(atr_stop_multiplier=Decimal("1"), reward_risk_ratio=Decimal("3"))

    signal = signal_of(generate(config))

    assert signal.risk_per_unit == Decimal("2")
    assert signal.stop_loss == Decimal("103")
    assert signal.take_profit == Decimal("111")
    assert signal.signal_config == config


@pytest.mark.parametrize(
    ("overrides", "reasons"),
    [
        ({"macd_histogram": Decimal("-0.1")}, ("direction_none",)),
        ({"ema_9": None}, ("evaluation_not_evaluated:insufficient_data",)),
        ({"timeframe": TimeFrame.M5}, ("evaluation_not_evaluated:unsupported_timeframe",)),
        ({"atr_14": None}, ("indicator_missing:atr_14",)),
        ({"atr_14": Decimal("0")}, ("atr_not_positive",)),
        ({"atr_14": Decimal("-1")}, ("atr_not_positive",)),
        ({"atr_14": Decimal("70")}, ("stop_loss_not_positive",)),
        ({"atr_14": Decimal("100")}, ("stop_loss_not_positive",)),
    ],
)
def test_no_signal_cases(overrides: dict[str, Any], reasons: tuple[str, ...]) -> None:
    outcome = generate(**overrides)

    assert outcome.status is SignalStatus.NO_SIGNAL
    assert outcome.signal is None
    assert outcome.reasons == reasons


def components(**overrides: Decimal) -> ScoreComponents:
    values = {
        "ema_9": Decimal("104"),
        "ema_50": Decimal("100"),
        "rsi_14": Decimal("60"),
        "volume": Decimal("20"),
        "volume_sma_20": Decimal("10"),
        "atr_14": Decimal("2"),
    }
    return compute_score_components(**(values | overrides))


def test_score_components_exactly_one() -> None:
    assert components() == ScoreComponents(trend=Decimal(1), volume=Decimal(1), rsi=Decimal(1))


def test_score_components_exactly_zero() -> None:
    result = components(ema_9=Decimal("100"), volume=Decimal("0"), rsi_14=Decimal("50"))

    assert result == ScoreComponents(trend=Decimal(0), volume=Decimal(0), rsi=Decimal(0))


def test_score_components_are_clamped() -> None:
    above = components(ema_9=Decimal("110"), volume=Decimal("30"))
    below = components(ema_9=Decimal("90"), rsi_14=Decimal("75"))

    assert (above.trend, above.volume) == (Decimal(1), Decimal(1))
    assert (below.trend, below.rsi) == (Decimal(0), Decimal(0))


@pytest.mark.parametrize(
    ("trend", "volume", "rsi", "expected"),
    [
        ("1", "0.5", "0.375", "62"),
        ("1", "0.5", "0.405", "64"),
        ("1", "0.5", "0.37503", "63"),
        ("0", "0", "0", "0"),
        ("1", "1", "1", "100"),
    ],
)
def test_technical_score_half_even(trend: str, volume: str, rsi: str, expected: str) -> None:
    score = compute_technical_score(
        ScoreComponents(trend=Decimal(trend), volume=Decimal(volume), rsi=Decimal(rsi))
    )

    assert score == Decimal(expected)
    assert str(score) == expected


@pytest.mark.parametrize(
    ("field", "overrides"),
    [
        ("instrument_id", {"instrument_id": ETH}),
        ("source", {"source": "other-source"}),
        ("timeframe", {"timeframe": TimeFrame.M5}),
        ("candle_open_time", {"open_time": T0 + timedelta(minutes=1)}),
    ],
)
def test_mismatched_evaluation_is_rejected(field: str, overrides: dict[str, Any]) -> None:
    evaluation = EmaTrendRsiStrategy().evaluate(make_input())

    with pytest.raises(ValueError, match=field):
        SignalEngine().generate(make_input(**overrides), evaluation)


@pytest.mark.parametrize(
    "values",
    [
        {"atr_stop_multiplier": Decimal("0")},
        {"reward_risk_ratio": Decimal("0")},
        {"atr_stop_multiplier": Decimal("-1")},
        {"reward_risk_ratio": Decimal("-2")},
        {"atr_stop_multiplier": 1.5},
        {"reward_risk_ratio": Decimal("NaN")},
    ],
)
def test_invalid_signal_config_is_rejected(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SignalConfig.model_validate(values)


@pytest.mark.parametrize(
    ("field", "offset"),
    [
        ("stop_loss", Decimal("0")),
        ("stop_loss", Decimal("1")),
        ("take_profit", Decimal("0")),
        ("take_profit", Decimal("-1")),
    ],
)
def test_signal_rejects_levels_on_the_wrong_side(field: str, offset: Decimal) -> None:
    signal = signal_of(generate())
    values: dict[str, Any] = dict(signal)
    values[field] = signal.reference_entry_price + offset

    with pytest.raises(ValidationError):
        Signal(**values)


def test_outcome_requires_signal_if_and_only_if_status_signal() -> None:
    signal = signal_of(generate())

    with pytest.raises(ValidationError):
        SignalOutcome(status=SignalStatus.SIGNAL, reasons=())
    with pytest.raises(ValidationError):
        SignalOutcome(status=SignalStatus.NO_SIGNAL, signal=signal, reasons=())


def test_generation_is_deterministic_and_ignores_the_global_context() -> None:
    strategy_input = make_input(close=Decimal("105.123456"), atr_14=Decimal("1.234567"))
    evaluation = EmaTrendRsiStrategy().evaluate(strategy_input)
    engine = SignalEngine()

    reference = engine.generate(strategy_input, evaluation)
    with localcontext() as context:
        context.prec = 3
        context.rounding = ROUND_DOWN
        changed = engine.generate(strategy_input, evaluation)

    assert changed == reference
    assert changed.model_dump_json() == reference.model_dump_json()
    assert engine.generate(strategy_input, evaluation) == reference
    assert signal_of(reference).risk_per_unit == Decimal("1.8518505")


def test_signal_is_traceable_to_strategy_and_candle() -> None:
    config = EmaTrendRsiConfig(rsi_max=Decimal("65"))
    strategy_input = make_input()
    evaluation = EmaTrendRsiStrategy(config).evaluate(strategy_input)

    signal = signal_of(SignalEngine().generate(strategy_input, evaluation))

    assert signal.strategy_id == evaluation.strategy_id == "ema_trend_rsi"
    assert signal.strategy_version == evaluation.strategy_version == "1.0.0"
    assert signal.strategy_config == config
    assert signal.model_dump()["strategy_config"]["rsi_max"] == Decimal("65")
    assert signal.instrument_id == BTC
    assert signal.source == SOURCE
    assert signal.timeframe is TimeFrame.M1
    assert signal.candle_open_time == evaluation.candle_open_time == T0
    assert signal.candle_close_time == evaluation.candle_close_time


def test_explanation_names_reference_price_and_heuristic_score() -> None:
    explanation = signal_of(generate()).explanation

    assert "a reference price, not an executable price" in explanation
    assert "heuristic score, not a probability" in explanation
    assert explanation == signal_of(generate()).explanation


def generate_with_long_evaluation(
    config: SignalConfig | None = None, **overrides: Any
) -> SignalOutcome:
    """Pair a LONG evaluation of the base input with a changed input for the same candle."""
    evaluation = EmaTrendRsiStrategy().evaluate(make_input())
    assert evaluation.direction is StrategyDirection.LONG
    return SignalEngine(config).generate(make_input(**overrides), evaluation)


def test_non_positive_volume_average_gives_no_signal() -> None:
    outcome = generate_with_long_evaluation(volume_sma_20=Decimal("0"))

    assert outcome.status is SignalStatus.NO_SIGNAL
    assert outcome.reasons == ("volume_average_not_positive",)


def test_reward_rounding_to_zero_gives_no_signal() -> None:
    # risk 1.5E-18 rounds half-even to 2E-18; reward 0.1 x 2E-18 rounds to 0.
    config = SignalConfig(reward_risk_ratio=Decimal("0.1"))

    outcome = generate_with_long_evaluation(config, atr_14=Decimal("1E-18"))

    assert outcome.status is SignalStatus.NO_SIGNAL
    assert outcome.reasons == ("price_levels_not_distinct",)


def test_levels_beyond_signal_precision_are_rejected() -> None:
    # 1E33 - 0.00015 needs 38 digits: it cannot be exact at 34 digits.
    entry = Decimal("1" + "0" * 33)

    with pytest.raises(ValueError, match="stop_loss cannot be represented exactly"):
        generate_with_long_evaluation(close=entry, atr_14=Decimal("0.0001"))


def decimals(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def test_levels_and_components_are_rounded_to_18_decimals() -> None:
    atr = Decimal("1.234567890123456789012345")

    signal = signal_of(generate(atr_14=atr, volume_sma_20=Decimal("9")))

    # 1.5 x atr = 1.8518518351851851835185175 rounds half-even up at the 18th decimal.
    assert signal.risk_per_unit == Decimal("1.851851835185185184")
    assert signal.stop_loss == Decimal("103.148148164814814816")
    # 2.0 x risk = 3.7037036703703703680 is exact at 18 decimals.
    assert signal.take_profit == Decimal("108.703703670370370368")
    # (12 / 9) / 2 at 34 digits = 0.6666666666666666666666666666666665.
    assert signal.score_components == ScoreComponents(
        trend=Decimal("1"), volume=Decimal("0.666666666666666667"), rsi=Decimal("1")
    )
    # Mean of the unrounded components: 88.88..., rounded to 89.
    assert signal.technical_score == Decimal("89")
    rounded = (
        signal.reference_entry_price,
        signal.stop_loss,
        signal.take_profit,
        signal.risk_per_unit,
        signal.score_components.trend,
        signal.score_components.volume,
        signal.score_components.rsi,
    )
    assert all(decimals(value) <= 18 for value in rounded)
    # Supporting indicators keep their full precision.
    assert dict(signal.supporting_indicators)["atr_14"] == atr
    assert str(dict(signal.supporting_indicators)["atr_14"]) == str(atr)


@pytest.mark.parametrize(
    ("atr", "risk", "stop_loss", "take_profit"),
    [
        # 18th decimal 0 is even: ...0|5 rounds down.
        (
            "2.0000000000000000005",
            "2.000000000000000000",
            "103.000000000000000000",
            "109.000000000000000000",
        ),
        # 18th decimal 1 is odd: ...1|5 rounds up to ...2.
        (
            "2.0000000000000000015",
            "2.000000000000000002",
            "102.999999999999999998",
            "109.000000000000000004",
        ),
    ],
)
def test_risk_rounds_half_even_at_the_18th_decimal(
    atr: str, risk: str, stop_loss: str, take_profit: str
) -> None:
    config = SignalConfig(atr_stop_multiplier=Decimal("1"), reward_risk_ratio=Decimal("2"))

    signal = signal_of(generate(config, atr_14=Decimal(atr)))

    assert str(signal.risk_per_unit) == risk
    assert str(signal.stop_loss) == stop_loss
    assert str(signal.take_profit) == take_profit


def test_risk_rounding_to_zero_gives_no_signal() -> None:
    # 1.5 x 1E-19 = 1.5E-19 rounds to 0 at 18 decimals.
    outcome = generate(atr_14=Decimal("1E-19"))

    assert outcome.status is SignalStatus.NO_SIGNAL
    assert outcome.reasons == ("risk_not_positive",)
