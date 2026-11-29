"""Strategy input and evaluation models."""

from enum import StrEnum
from typing import Annotated, Self

from pydantic import SerializeAsAny, StringConstraints, model_validator

from app.domain.market import DataSourceId, InstrumentId, OHLCVCandle, TimeFrame
from app.domain.market.values import DomainModel, UtcDatetime
from app.indicators.models import IndicatorSnapshot

StrategyId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
StrategyVersion = Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]
ConditionName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class StrategyDirection(StrEnum):
    """Spot is LONG-only; there is no SHORT direction."""

    LONG = "long"
    NONE = "none"


class EvaluationStatus(StrEnum):
    EVALUATED = "evaluated"
    INSUFFICIENT_DATA = "insufficient_data"
    UNSUPPORTED_TIMEFRAME = "unsupported_timeframe"


class StrategyConfig(DomainModel):
    """Base class of explicit, validated strategy configurations."""


class ConditionResult(DomainModel):
    name: ConditionName
    passed: bool


class StrategyInput(DomainModel):
    """One finalized candle and the indicator snapshot calculated at its close."""

    candle: OHLCVCandle
    indicators: IndicatorSnapshot

    @model_validator(mode="after")
    def _validate_input(self) -> Self:
        candle, snapshot = self.candle, self.indicators
        if not candle.is_final:
            raise ValueError("candle must be finalized")
        for name in ("instrument_id", "source", "timeframe", "open_time", "close_time"):
            if getattr(candle, name) != getattr(snapshot, name):
                raise ValueError(f"candle and indicator snapshot {name} must match")
        return self


class StrategyEvaluation(DomainModel):
    """Analysis of one candle by one strategy version. Not a signal and not an order."""

    strategy_id: StrategyId
    strategy_version: StrategyVersion
    config: SerializeAsAny[StrategyConfig]
    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    candle_open_time: UtcDatetime
    candle_close_time: UtcDatetime
    status: EvaluationStatus
    direction: StrategyDirection
    entry_conditions: tuple[ConditionResult, ...] = ()
    exit_conditions: tuple[ConditionResult, ...] = ()
    exit_long: bool | None
    reasons: tuple[str, ...] = ()
    explanation: str

    @model_validator(mode="after")
    def _validate_consistency(self) -> Self:
        if self.candle_close_time <= self.candle_open_time:
            raise ValueError("candle_close_time must be after candle_open_time")
        if self.status is not EvaluationStatus.EVALUATED:
            if self.direction is not StrategyDirection.NONE:
                raise ValueError("an unevaluated result must have direction none")
            if self.exit_long is not None:
                raise ValueError("an unevaluated result must have exit_long None")
            if self.entry_conditions or self.exit_conditions:
                raise ValueError("an unevaluated result must not contain conditions")
            return self
        if not self.entry_conditions or not self.exit_conditions:
            raise ValueError("an evaluated result must contain entry and exit conditions")
        if self.exit_long is None:
            raise ValueError("an evaluated result must have exit_long set")
        if self.direction is StrategyDirection.LONG and not all(
            condition.passed for condition in self.entry_conditions
        ):
            raise ValueError("direction long requires every entry condition to pass")
        return self
