"""Signal models: traceable LONG analyses with reference levels. Never orders."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import Field, SerializeAsAny, model_validator

from app.domain.market import DataSourceId, InstrumentId, TimeFrame
from app.domain.market.values import DomainModel, FiniteDecimal, PositiveDecimal, UtcDatetime
from app.strategies.models import (
    StrategyConfig,
    StrategyDirection,
    StrategyId,
    StrategyVersion,
)

SUPPORTING_INDICATORS: tuple[str, ...] = (
    "ema_9",
    "ema_20",
    "ema_50",
    "rsi_14",
    "macd_histogram",
    "volume_sma_20",
    "atr_14",
)

UnitDecimal = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
TechnicalScore = Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)]


class SignalStatus(StrEnum):
    SIGNAL = "signal"
    NO_SIGNAL = "no_signal"


class SignalConfig(DomainModel):
    atr_stop_multiplier: PositiveDecimal = Decimal("1.5")
    reward_risk_ratio: PositiveDecimal = Decimal("2.0")


class ScoreComponents(DomainModel):
    """Heuristic components in ``[0, 1]``; not probabilities."""

    trend: UnitDecimal
    volume: UnitDecimal
    rsi: UnitDecimal


class Signal(DomainModel):
    """LONG signal with a reference entry price. Not an order and not risk-validated."""

    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    candle_open_time: UtcDatetime
    candle_close_time: UtcDatetime
    signal_time: UtcDatetime
    direction: StrategyDirection
    strategy_id: StrategyId
    strategy_version: StrategyVersion
    strategy_config: SerializeAsAny[StrategyConfig]
    reference_entry_price: PositiveDecimal
    stop_loss: PositiveDecimal
    take_profit: PositiveDecimal
    risk_per_unit: PositiveDecimal
    technical_score: TechnicalScore
    score_components: ScoreComponents
    supporting_indicators: tuple[tuple[str, FiniteDecimal], ...]
    signal_config: SignalConfig
    explanation: str

    @model_validator(mode="after")
    def _validate_signal(self) -> Self:
        if self.direction is not StrategyDirection.LONG:
            raise ValueError("a signal must have direction long")
        if self.candle_close_time <= self.candle_open_time:
            raise ValueError("candle_close_time must be after candle_open_time")
        if self.signal_time != self.candle_close_time:
            raise ValueError("signal_time must equal candle_close_time")
        if not self.stop_loss < self.reference_entry_price < self.take_profit:
            raise ValueError("required: stop_loss < reference_entry_price < take_profit")
        if self.technical_score != self.technical_score.to_integral_value():
            raise ValueError("technical_score must be a whole number")
        names = tuple(name for name, _ in self.supporting_indicators)
        if names != SUPPORTING_INDICATORS:
            raise ValueError("supporting_indicators must follow the fixed indicator order")
        return self


class SignalOutcome(DomainModel):
    status: SignalStatus
    signal: Signal | None = None
    reasons: tuple[str, ...]

    @model_validator(mode="after")
    def _validate_outcome(self) -> Self:
        if (self.status is SignalStatus.SIGNAL) != (self.signal is not None):
            raise ValueError("signal must be present if and only if status is signal")
        return self
