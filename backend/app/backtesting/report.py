"""Performance report of one completed backtest run (TASK-021).

Pure domain code: the report only reads an existing ``BacktestResult``. It does not
re-run the simulation, create fills or add execution assumptions, and it describes this
simulation only; it is no evidence of future profit.

Monetary amounts are in the quote asset of the run. Ratios are fractions (``0.05`` is
5%) and are neither annualised nor rounded to cents. Sums, differences and comparisons
use the exact local context of paper trading; divisions use a separate local context of
34 significant digits with ``ROUND_HALF_EVEN``. The global Decimal context is never used.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    Underflow,
    localcontext,
)
from typing import Annotated

from pydantic import Field, SerializeAsAny, ValidationError

from app.backtesting.engine import BacktestError
from app.backtesting.models import (
    BacktestCandleState,
    BacktestConfig,
    BacktestResult,
    EntryRejectionReason,
)
from app.domain.market.values import (
    DomainModel,
    FiniteDecimal,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.indicators import IndicatorSettings
from app.paper_trading.calculations import exact_context
from app.signals import SignalConfig
from app.strategies import StrategyConfig
from app.strategies.models import StrategyId, StrategyVersion

RATIO_PRECISION = 34


class BacktestReportError(BacktestError, ValueError):
    """The backtest result is inconsistent or holds unrepresentable amounts.

    No partial report is produced.
    """


class BacktestFinancialSummary(DomainModel):
    """Money outcome of the run in the quote asset.

    ``total_pnl = final_equity - starting_cash = realized_pnl + unrealized_pnl`` and
    ``total_return = total_pnl / starting_cash``. ``total_fees_paid`` sums the fees of the
    booked fills only; they are already part of every PnL figure.
    """

    starting_cash: PositiveDecimal
    final_cash: NonNegativeDecimal
    final_equity: NonNegativeDecimal
    realized_pnl: FiniteDecimal
    unrealized_pnl: FiniteDecimal
    total_pnl: FiniteDecimal
    total_return: FiniteDecimal
    total_fees_paid: NonNegativeDecimal
    # True when an open end position is valued into final_equity; it is no closed trade.
    open_position_valued: bool
    open_position_quantity: NonNegativeDecimal
    open_position_net_value: NonNegativeDecimal | None
    open_position_entry_cost: PositiveDecimal | None


class EntryRejectionCount(DomainModel):
    reason: EntryRejectionReason
    count: Annotated[int, Field(ge=0)]


class BacktestTradeStatistics(DomainModel):
    """Closed-trade statistics on net ``realized_pnl`` (after fees on both legs).

    ``gross_profit`` and ``gross_loss`` aggregate net trade amounts, not amounts before
    fees. ``win_rate`` and ``average_trade_pnl`` are ``None`` without closed trades;
    ``profit_factor`` is ``None`` when ``gross_loss`` is zero. Rejected entries are
    attempts, never trades or losses.
    """

    fill_count: Annotated[int, Field(ge=0)]
    closed_trade_count: Annotated[int, Field(ge=0)]
    winning_trade_count: Annotated[int, Field(ge=0)]
    losing_trade_count: Annotated[int, Field(ge=0)]
    break_even_trade_count: Annotated[int, Field(ge=0)]
    win_rate: NonNegativeDecimal | None
    gross_profit: NonNegativeDecimal
    gross_loss: NonNegativeDecimal
    profit_factor: NonNegativeDecimal | None
    average_trade_pnl: FiniteDecimal | None
    rejected_entry_count: Annotated[int, Field(ge=0)]
    # Every rejection reason in declaration order, including zero counts.
    rejected_entries_by_reason: tuple[EntryRejectionCount, ...]


class BacktestDrawdown(DomainModel):
    """Largest relative drop of equity from its running peak, measured on candle closes.

    The series starts with ``starting_cash`` at the window start, followed by the equity
    of every trading candle at its close time. ``amount`` belongs to the largest
    fraction; it is not an independent maximum of absolute losses. Intrabar drawdown is
    not measured. Without a drawdown the fraction and amount are zero and the times and
    equities are ``None``.
    """

    max_drawdown_fraction: NonNegativeDecimal
    max_drawdown_amount: NonNegativeDecimal
    peak_time: UtcDatetime | None
    trough_time: UtcDatetime | None
    peak_equity: PositiveDecimal | None
    trough_equity: NonNegativeDecimal | None


class BacktestPerformanceReport(DomainModel):
    """Provenance and performance of one backtest run; no fill or candle history."""

    # Instrument, source, timeframe, quote asset, UTC window [start, end), starting cash,
    # desired quantity and the original static simulation assumptions.
    config: BacktestConfig
    strategy_id: StrategyId
    strategy_version: StrategyVersion
    strategy_config: SerializeAsAny[StrategyConfig]
    signal_config: SignalConfig
    indicator_settings: IndicatorSettings
    data_start: UtcDatetime
    warmup_candle_count: Annotated[int, Field(ge=0)]
    trading_candle_count: Annotated[int, Field(ge=1)]
    financials: BacktestFinancialSummary
    trades: BacktestTradeStatistics
    drawdown: BacktestDrawdown


def build_performance_report(result: BacktestResult) -> BacktestPerformanceReport:
    """Report on an existing backtest result; raise ``BacktestReportError`` if inconsistent."""
    try:
        with localcontext(exact_context()):
            last, held_value = _validate(result)
            financials = _financials(result, last, held_value)
            trades = _trade_statistics(result)
            drawdown = _drawdown(result)
        return BacktestPerformanceReport(
            config=result.config,
            strategy_id=result.strategy_id,
            strategy_version=result.strategy_version,
            strategy_config=result.strategy_config,
            signal_config=result.signal_config,
            indicator_settings=result.indicator_settings,
            data_start=result.data_start,
            warmup_candle_count=result.warmup_candle_count,
            trading_candle_count=result.trading_candle_count,
            financials=financials,
            trades=trades,
            drawdown=drawdown,
        )
    except DecimalException as error:
        raise BacktestReportError(
            f"Backtest result holds an unrepresentable amount: {type(error).__name__}"
        ) from error
    except ValidationError as error:
        raise BacktestReportError(f"Backtest result gives an invalid report: {error}") from error


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    context = Context(
        prec=RATIO_PRECISION,
        rounding=ROUND_HALF_EVEN,
        Emax=999999,
        Emin=-999999,
        traps=[InvalidOperation, DivisionByZero, Overflow, Underflow],
    )
    return context.divide(numerator, denominator)


def _position_value(state: BacktestCandleState) -> Decimal:
    if (state.position_quantity == 0) != (state.position_net_value is None):
        raise BacktestReportError(
            f"Candle state at {state.open_time.isoformat()} has an inconsistent position."
        )
    return Decimal(0) if state.position_net_value is None else state.position_net_value


def _validate(result: BacktestResult) -> tuple[BacktestCandleState, Decimal]:
    config = result.config
    states = result.candle_states
    if not states:
        raise BacktestReportError("Backtest result has no candle states.")
    if len(states) != result.trading_candle_count:
        raise BacktestReportError(
            f"Backtest result has {len(states)} candle states for "
            f"{result.trading_candle_count} trading candles."
        )
    expected_open = config.start
    for state in states:
        if state.open_time != expected_open:
            raise BacktestReportError(
                f"Candle state at {state.open_time.isoformat()} does not continue the "
                f"trading window at {expected_open.isoformat()}."
            )
        if state.close_time - state.open_time != config.timeframe.duration:
            raise BacktestReportError(
                f"Candle state at {state.open_time.isoformat()} does not span one "
                f"{config.timeframe} interval."
            )
        if state.equity != state.cash + _position_value(state):
            raise BacktestReportError(
                f"Candle state at {state.open_time.isoformat()} has equity unequal to cash "
                "plus position value."
            )
        expected_open = state.close_time
    if expected_open != config.end:
        raise BacktestReportError("Candle states do not end at the end of the trading window.")

    last = states[-1]
    if result.final_cash != last.cash:
        raise BacktestReportError("Final cash differs from the cash of the last candle state.")
    if result.realized_pnl != last.realized_pnl:
        raise BacktestReportError(
            "Realized PnL differs from the realized PnL of the last candle state."
        )
    trade_pnl = sum((trade.realized_pnl for trade in result.trades), Decimal(0))
    if trade_pnl != result.realized_pnl:
        raise BacktestReportError("Realized PnL differs from the sum of closed-trade PnL.")
    held_value = _position_value(last)
    position = result.open_position
    if position is None:
        if last.position_quantity != 0:
            raise BacktestReportError("Last candle state holds a position, but none is open.")
    elif last.position_quantity != position.quantity:
        raise BacktestReportError(
            "Open position quantity differs from the quantity of the last candle state."
        )
    return last, held_value


def _financials(
    result: BacktestResult, last: BacktestCandleState, held_value: Decimal
) -> BacktestFinancialSummary:
    config = result.config
    position = result.open_position
    unrealized = Decimal(0) if position is None else held_value - position.total_entry_cost
    total_pnl = last.equity - config.starting_cash
    if total_pnl != result.realized_pnl + unrealized:
        raise BacktestReportError(
            "Total PnL differs from realized plus unrealized PnL of the open position."
        )
    return BacktestFinancialSummary(
        starting_cash=config.starting_cash,
        final_cash=result.final_cash,
        final_equity=last.equity,
        realized_pnl=result.realized_pnl,
        unrealized_pnl=unrealized,
        total_pnl=total_pnl,
        total_return=_ratio(total_pnl, config.starting_cash),
        total_fees_paid=sum((fill.fee for fill in result.fills), Decimal(0)),
        open_position_valued=position is not None,
        open_position_quantity=last.position_quantity,
        open_position_net_value=last.position_net_value,
        open_position_entry_cost=None if position is None else position.total_entry_cost,
    )


def _sum_where(values: list[Decimal], keep: Callable[[Decimal], bool]) -> Decimal:
    return sum((value for value in values if keep(value)), Decimal(0))


def _trade_statistics(result: BacktestResult) -> BacktestTradeStatistics:
    pnls = [trade.realized_pnl for trade in result.trades]
    count = len(pnls)
    wins = sum(1 for pnl in pnls if pnl > 0)
    losses = sum(1 for pnl in pnls if pnl < 0)
    gross_profit = _sum_where(pnls, lambda pnl: pnl > 0)
    gross_loss = -_sum_where(pnls, lambda pnl: pnl < 0)
    reasons = [rejection.reason for rejection in result.rejected_entries]
    return BacktestTradeStatistics(
        fill_count=len(result.fills),
        closed_trade_count=count,
        winning_trade_count=wins,
        losing_trade_count=losses,
        break_even_trade_count=count - wins - losses,
        win_rate=None if count == 0 else _ratio(Decimal(wins), Decimal(count)),
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        profit_factor=None if gross_loss == 0 else _ratio(gross_profit, gross_loss),
        average_trade_pnl=None if count == 0 else _ratio(result.realized_pnl, Decimal(count)),
        rejected_entry_count=len(reasons),
        rejected_entries_by_reason=tuple(
            EntryRejectionCount(reason=reason, count=reasons.count(reason))
            for reason in EntryRejectionReason
        ),
    )


@dataclass(frozen=True, slots=True)
class _Drop:
    amount: Decimal
    peak: Decimal
    peak_time: datetime
    trough: Decimal
    trough_time: datetime

    def is_larger_than(self, other: _Drop | None) -> bool:
        # amount / peak > other.amount / other.peak, exactly, with positive peaks.
        return other is None or self.amount * other.peak > other.amount * self.peak


def _drawdown(result: BacktestResult) -> BacktestDrawdown:
    config = result.config
    peak, peak_time = config.starting_cash, config.start
    largest: _Drop | None = None
    for state in result.candle_states:
        if state.equity > peak:
            # A strictly higher equity is a new peak; an equal one keeps the first peak time.
            peak, peak_time = state.equity, state.close_time
            continue
        amount = peak - state.equity
        if amount == 0:
            continue
        drop = _Drop(amount, peak, peak_time, state.equity, state.close_time)
        # Strictly larger only: an equal maximum keeps the first trough.
        if drop.is_larger_than(largest):
            largest = drop
    if largest is None:
        return BacktestDrawdown(
            max_drawdown_fraction=Decimal(0),
            max_drawdown_amount=Decimal(0),
            peak_time=None,
            trough_time=None,
            peak_equity=None,
            trough_equity=None,
        )
    return BacktestDrawdown(
        max_drawdown_fraction=_ratio(largest.amount, largest.peak),
        max_drawdown_amount=largest.amount,
        peak_time=largest.peak_time,
        trough_time=largest.trough_time,
        peak_equity=largest.peak,
        trough_equity=largest.trough,
    )
