"""Deterministic offline backtesting of one instrument, source and timeframe.

Pure domain code: no API, database, network or clock. Fills are simulations, never
orders, paper-account mutations or risk-engine input. ``build_performance_report``
summarises one completed result without re-running the simulation.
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
from app.backtesting.report import (
    BacktestDrawdown,
    BacktestFinancialSummary,
    BacktestPerformanceReport,
    BacktestReportError,
    BacktestTradeStatistics,
    EntryRejectionCount,
    build_performance_report,
)

__all__ = [
    "AssumptionOrigin",
    "BacktestCandleState",
    "BacktestConfig",
    "BacktestDrawdown",
    "BacktestEntryRejection",
    "BacktestError",
    "BacktestFill",
    "BacktestFinancialSummary",
    "BacktestInputError",
    "BacktestOpenPosition",
    "BacktestPerformanceReport",
    "BacktestReportError",
    "BacktestResult",
    "BacktestRunError",
    "BacktestTrade",
    "BacktestTradeStatistics",
    "EntryRejectionCount",
    "EntryRejectionReason",
    "ExecutionAssumptions",
    "FillReason",
    "SimulationPhase",
    "build_performance_report",
    "run_backtest",
]
