"""Strategy protocol."""

from typing import Protocol

from app.domain.market import TimeFrame
from app.strategies.models import StrategyConfig, StrategyEvaluation, StrategyInput


class Strategy(Protocol):
    """Deterministic, stateless analysis of one finalized candle.

    A strategy never executes orders and never creates signals; the signal engine
    evaluates its results later.
    """

    @property
    def strategy_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    @property
    def supported_timeframes(self) -> tuple[TimeFrame, ...]: ...

    @property
    def required_indicators(self) -> tuple[str, ...]: ...

    @property
    def config(self) -> StrategyConfig: ...

    def evaluate(self, strategy_input: StrategyInput) -> StrategyEvaluation: ...
