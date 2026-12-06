"""Deterministic offline backtesting of one instrument, source and timeframe.

Pure domain code: no API, database, network or clock. Fills are simulations, never
orders, paper-account mutations or risk-engine input.
"""

from app.backtesting.engine import (
    BacktestError,
    BacktestInputError,
    BacktestRunError,
    run_backtest,
)
from app.backtesting.models import (
    AssumptionOrigin,
    BacktestCandleState,
    BacktestConfig,
    BacktestEntryRejection,
    BacktestFill,
    BacktestOpenPosition,
    BacktestResult,
    BacktestTrade,
    EntryRejectionReason,
    ExecutionAssumptions,
    FillReason,
    SimulationPhase,
)

__all__ = [
    "AssumptionOrigin",
    "BacktestCandleState",
    "BacktestConfig",
    "BacktestEntryRejection",
    "BacktestError",
    "BacktestFill",
    "BacktestInputError",
    "BacktestOpenPosition",
    "BacktestResult",
    "BacktestRunError",
    "BacktestTrade",
    "EntryRejectionReason",
    "ExecutionAssumptions",
    "FillReason",
    "SimulationPhase",
    "run_backtest",
]
