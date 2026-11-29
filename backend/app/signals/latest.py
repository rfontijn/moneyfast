"""Latest signals derived from the latest scanner results: pure, read-only, in memory."""

from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import ValidationError, model_validator

from app.domain.market.values import DomainModel, UtcDatetime
from app.scanner.models import MarketScanResult, ScannerResults, ScanTarget, TargetValidity
from app.signals.engine import SignalEngine
from app.signals.models import Signal, SignalStatus
from app.strategies.base import Strategy
from app.strategies.models import (
    StrategyEvaluation,
    StrategyId,
    StrategyInput,
    StrategyVersion,
)

SCAN_DATA_MISSING = "scan_data_missing"
STRATEGY_INPUT_INVALID = "strategy_input_invalid"
NOT_IN_CURRENT_READY_TARGETS = "not_in_current_ready_targets"


class LatestSignalStatus(StrEnum):
    SIGNAL = "signal"
    NO_SIGNAL = "no_signal"
    NOT_CURRENT = "not_current"


class LatestSignalItem(DomainModel):
    target: ScanTarget
    status: LatestSignalStatus
    reasons: tuple[str, ...]
    evaluation: StrategyEvaluation | None = None
    signal: Signal | None = None

    @model_validator(mode="after")
    def _validate_item(self) -> Self:
        if self.status is LatestSignalStatus.NOT_CURRENT:
            if self.evaluation is not None or self.signal is not None:
                raise ValueError("a not_current item has no evaluation or signal")
        elif self.evaluation is None:
            raise ValueError("an evaluated item must contain its evaluation")
        elif (self.status is LatestSignalStatus.SIGNAL) != (self.signal is not None):
            raise ValueError("signal must be present if and only if status is signal")
        return self


class LatestSignals(DomainModel):
    scan_id: UUID
    as_of: UtcDatetime
    checked_at: UtcDatetime
    strategy_id: StrategyId
    strategy_version: StrategyVersion
    items: tuple[LatestSignalItem, ...]


def _not_current(target: ScanTarget, *reasons: str) -> LatestSignalItem:
    return LatestSignalItem(
        target=target,
        status=LatestSignalStatus.NOT_CURRENT,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _build_item(
    result: MarketScanResult,
    validity: TargetValidity,
    is_current_ready: bool,
    strategy: Strategy,
    engine: SignalEngine,
) -> LatestSignalItem:
    reasons = [reason.value for reason in validity.reasons]
    is_current = is_current_ready and validity.is_current
    if not is_current and not reasons:
        reasons.append(NOT_IN_CURRENT_READY_TARGETS)
    if result.candle is None or result.indicators is None:
        return _not_current(result.target, *reasons, SCAN_DATA_MISSING)
    if not is_current:
        return _not_current(result.target, *reasons)
    try:
        strategy_input = StrategyInput(candle=result.candle, indicators=result.indicators)
    except ValidationError:
        return _not_current(result.target, STRATEGY_INPUT_INVALID)
    evaluation = strategy.evaluate(strategy_input)
    outcome = engine.generate(strategy_input, evaluation)
    status = (
        LatestSignalStatus.SIGNAL
        if outcome.status is SignalStatus.SIGNAL
        else LatestSignalStatus.NO_SIGNAL
    )
    return LatestSignalItem(
        target=result.target,
        status=status,
        reasons=outcome.reasons,
        evaluation=evaluation,
        signal=outcome.signal,
    )


def build_latest_signals(
    results: ScannerResults, strategy: Strategy, engine: SignalEngine
) -> LatestSignals:
    """Evaluate only targets that are still current; never signal on stale data."""
    run = results.run
    if len(run.results) != len(results.validity):
        raise ValueError("validity must contain one entry per run result")
    items: list[LatestSignalItem] = []
    for result, validity in zip(run.results, results.validity, strict=True):
        if validity.target != result.target:
            raise ValueError("validity must follow the order of the run results")
        is_current_ready = result.target in results.current_ready_targets
        items.append(_build_item(result, validity, is_current_ready, strategy, engine))
    return LatestSignals(
        scan_id=run.scan_id,
        as_of=run.as_of,
        checked_at=results.checked_at,
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        items=tuple(items),
    )
