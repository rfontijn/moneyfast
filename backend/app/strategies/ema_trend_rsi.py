"""Baseline strategy ``ema_trend_rsi``: EMA trend with RSI, MACD and volume confirmation."""

from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation, Overflow
from typing import Self

from pydantic import model_validator

from app.domain.market import TimeFrame
from app.domain.market.values import FiniteDecimal
from app.strategies.models import (
    ConditionResult,
    EvaluationStatus,
    StrategyConfig,
    StrategyDirection,
    StrategyEvaluation,
    StrategyInput,
)

STRATEGY_ID = "ema_trend_rsi"
STRATEGY_VERSION = "1.0.0"
SUPPORTED_TIMEFRAMES: tuple[TimeFrame, ...] = (TimeFrame.M1,)
REQUIRED_INDICATORS: tuple[str, ...] = (
    "ema_9",
    "ema_20",
    "ema_50",
    "rsi_14",
    "macd_histogram",
    "volume_sma_20",
)


class EmaTrendRsiConfig(StrategyConfig):
    rsi_min: FiniteDecimal = Decimal("50")
    rsi_max: FiniteDecimal = Decimal("70")
    exit_rsi: FiniteDecimal = Decimal("75")
    min_relative_volume: FiniteDecimal = Decimal("1.0")

    @model_validator(mode="after")
    def _validate_config(self) -> Self:
        if not Decimal(0) <= self.rsi_min < self.rsi_max <= self.exit_rsi <= Decimal(100):
            raise ValueError("required: 0 <= rsi_min < rsi_max <= exit_rsi <= 100")
        if self.min_relative_volume <= 0:
            raise ValueError("min_relative_volume must be greater than 0")
        return self


def _exact_product(left: Decimal, right: Decimal) -> Decimal:
    digits = len(left.as_tuple().digits) + len(right.as_tuple().digits)
    context = Context(
        prec=digits,
        rounding=ROUND_HALF_EVEN,
        traps=[InvalidOperation, Overflow, Inexact],
    )
    return context.multiply(left, right)


class EmaTrendRsiStrategy:
    """Stateless LONG-only evaluation of one finalized ``1m`` candle."""

    def __init__(self, config: EmaTrendRsiConfig | None = None) -> None:
        self._config = config if config is not None else EmaTrendRsiConfig()

    @property
    def strategy_id(self) -> str:
        return STRATEGY_ID

    @property
    def version(self) -> str:
        return STRATEGY_VERSION

    @property
    def supported_timeframes(self) -> tuple[TimeFrame, ...]:
        return SUPPORTED_TIMEFRAMES

    @property
    def required_indicators(self) -> tuple[str, ...]:
        return REQUIRED_INDICATORS

    @property
    def config(self) -> EmaTrendRsiConfig:
        return self._config

    def evaluate(self, strategy_input: StrategyInput) -> StrategyEvaluation:
        candle = strategy_input.candle
        snapshot = strategy_input.indicators

        if candle.timeframe not in SUPPORTED_TIMEFRAMES:
            supported = ", ".join(timeframe.value for timeframe in SUPPORTED_TIMEFRAMES)
            return self._result(
                strategy_input,
                status=EvaluationStatus.UNSUPPORTED_TIMEFRAME,
                reasons=(f"timeframe_unsupported:{candle.timeframe.value}",),
                detail=f"Supported timeframes: {supported}.",
            )

        ema_9 = snapshot.ema_9
        ema_20 = snapshot.ema_20
        ema_50 = snapshot.ema_50
        rsi_14 = snapshot.rsi_14
        macd_histogram = snapshot.macd_histogram
        volume_sma_20 = snapshot.volume_sma_20
        if (
            ema_9 is None
            or ema_20 is None
            or ema_50 is None
            or rsi_14 is None
            or macd_histogram is None
            or volume_sma_20 is None
        ):
            missing = tuple(name for name in REQUIRED_INDICATORS if getattr(snapshot, name) is None)
            return self._result(
                strategy_input,
                status=EvaluationStatus.INSUFFICIENT_DATA,
                reasons=tuple(f"indicator_missing:{name}" for name in missing),
                detail=f"Missing indicators: {', '.join(missing)}.",
            )

        config = self._config
        close = candle.close
        volume_confirmed = volume_sma_20 > 0 and (
            candle.volume >= _exact_product(volume_sma_20, config.min_relative_volume)
        )
        entry = (
            ConditionResult(name="ema_trend", passed=ema_9 > ema_20 > ema_50),
            ConditionResult(name="close_above_ema_20", passed=close > ema_20),
            ConditionResult(name="rsi_band", passed=config.rsi_min <= rsi_14 <= config.rsi_max),
            ConditionResult(name="macd_positive", passed=macd_histogram > 0),
            ConditionResult(name="volume_confirmation", passed=volume_confirmed),
        )
        exit_ = (
            ConditionResult(name="ema_9_below_ema_20", passed=ema_9 < ema_20),
            ConditionResult(name="rsi_above_exit", passed=rsi_14 > config.exit_rsi),
            ConditionResult(name="close_below_ema_50", passed=close < ema_50),
        )
        is_long = all(condition.passed for condition in entry)
        exit_long = any(condition.passed for condition in exit_)

        reasons: list[str] = []
        if is_long:
            reasons.append("entry_conditions_met")
        else:
            reasons.extend(f"entry_failed:{c.name}" for c in entry if not c.passed)
        reasons.extend(f"exit_triggered:{c.name}" for c in exit_ if c.passed)

        entry_text = ", ".join(f"{c.name} {'passed' if c.passed else 'failed'}" for c in entry)
        exit_text = ", ".join(f"{c.name} {'met' if c.passed else 'not met'}" for c in exit_)
        return self._result(
            strategy_input,
            status=EvaluationStatus.EVALUATED,
            direction=StrategyDirection.LONG if is_long else StrategyDirection.NONE,
            entry_conditions=entry,
            exit_conditions=exit_,
            exit_long=exit_long,
            reasons=tuple(reasons),
            detail=(
                f"Entry conditions: {entry_text}. Exit conditions: {exit_text}; "
                f"exit_long {str(exit_long).lower()}."
            ),
        )

    def _result(
        self,
        strategy_input: StrategyInput,
        *,
        status: EvaluationStatus,
        reasons: tuple[str, ...],
        detail: str,
        direction: StrategyDirection = StrategyDirection.NONE,
        entry_conditions: tuple[ConditionResult, ...] = (),
        exit_conditions: tuple[ConditionResult, ...] = (),
        exit_long: bool | None = None,
    ) -> StrategyEvaluation:
        candle = strategy_input.candle
        explanation = (
            f"{STRATEGY_ID} {STRATEGY_VERSION} on the {candle.timeframe.value} candle opened at "
            f"{candle.open_time.isoformat()}: status {status.value}, direction "
            f"{direction.value}. {detail}"
        )
        return StrategyEvaluation(
            strategy_id=STRATEGY_ID,
            strategy_version=STRATEGY_VERSION,
            config=self._config,
            instrument_id=candle.instrument_id,
            source=candle.source,
            timeframe=candle.timeframe,
            candle_open_time=candle.open_time,
            candle_close_time=candle.close_time,
            status=status,
            direction=direction,
            entry_conditions=entry_conditions,
            exit_conditions=exit_conditions,
            exit_long=exit_long,
            reasons=reasons,
            explanation=explanation,
        )
