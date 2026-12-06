"""Deterministic offline backtest of one instrument, source and timeframe.

Pure domain code without I/O, database, network, clock or global Decimal context. Signals
are recomputed from the supplied historical candles with the existing indicator engine,
strategy and signal engine; stored or current scanner signals are never used. At most one
LONG spot position is held. Fills are simulated and never become orders, paper-account
mutations or risk-engine input.

Per trading candle: open actions (entry attempt or planned/gap exit), then intrabar stop
and target triggers, then the strategy on the close. A close signal only schedules an
entry attempt for the immediately following open. Every OHLC price is a midpoint proxy:
``ask = p × (1 + spread / 2)`` and ``bid = p × (1 − spread / 2)``. A BUY fills at the
open ask plus slippage, rounded up to the price step; a SELL fills at its bid or trigger
reference minus slippage, rounded down. All arithmetic is exact; besides those step
roundings, an inexact or unrepresentable amount raises ``BacktestRunError``.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, localcontext

from app.backtesting.models import (
    BacktestCandleState,
    BacktestConfig,
    BacktestEntryRejection,
    BacktestFill,
    BacktestOpenPosition,
    BacktestResult,
    BacktestTrade,
    EntryRejectionReason,
    FillReason,
    SimulationPhase,
)
from app.domain.market import OHLCVCandle, RoundingDirection, TradeSide, round_to_step
from app.indicators import (
    DEFAULT_INDICATOR_SETTINGS,
    IndicatorInputError,
    IndicatorSettings,
    IndicatorSnapshot,
    compute_snapshots,
)
from app.paper_trading.calculations import entry_amounts, exact_context, exit_amounts
from app.signals import Signal, SignalEngine, SignalStatus
from app.strategies import EmaTrendRsiStrategy, Strategy, StrategyInput


class BacktestError(Exception):
    """Base error of the backtesting engine."""


class BacktestInputError(BacktestError, ValueError):
    """The strategy or the candle series cannot be backtested; nothing was simulated."""


class BacktestRunError(BacktestError):
    """The simulation cannot continue at a specific candle and phase.

    Raised for a required exit that violates the market rules and for inexact or
    unrepresentable amounts. No invalid fill is produced and no exit is skipped.
    """

    def __init__(
        self,
        message: str,
        *,
        candle_open_time: datetime,
        phase: SimulationPhase,
    ) -> None:
        super().__init__(
            f"{message} (candle opened at {candle_open_time.isoformat()}, phase {phase.value})"
        )
        self.message = message
        self.candle_open_time = candle_open_time
        self.phase = phase


def run_backtest(
    config: BacktestConfig,
    candles: Sequence[OHLCVCandle],
    *,
    strategy: Strategy | None = None,
    indicator_settings: IndicatorSettings = DEFAULT_INDICATOR_SETTINGS,
    signal_engine: SignalEngine | None = None,
) -> BacktestResult:
    """Simulate ``strategy`` (default ``ema_trend_rsi``) over the trading window.

    ``candles`` holds the contiguous series: an optional warm-up directly before
    ``config.start`` followed by every candle of ``[start, end)``. Warm-up candles only
    feed the indicators; they produce no signal and no transaction.
    """
    if strategy is None:
        strategy = EmaTrendRsiStrategy()
    if signal_engine is None:
        signal_engine = SignalEngine()
    if config.timeframe not in strategy.supported_timeframes:
        raise BacktestInputError(
            f"Strategy {strategy.strategy_id} does not support timeframe {config.timeframe.value}"
        )
    series, warmup_count = _validate_series(config, candles)
    snapshots = _snapshots(series, indicator_settings)

    simulation = _Simulation(config)
    pending_entry: Signal | None = None
    exit_planned = False
    states: list[BacktestCandleState] = []
    for index in range(warmup_count, len(series)):
        candle = series[index]
        # 1. Open actions: a gap or planned exit of a held position, or a planned entry.
        if simulation.position is not None:
            simulation.exit_at_open(candle, exit_planned=exit_planned)
        elif pending_entry is not None:
            simulation.attempt_entry(candle, pending_entry)
        pending_entry = None
        exit_planned = False
        # 2. Intrabar triggers, including on the entry candle.
        if simulation.position is not None:
            simulation.exit_intrabar(candle)
        # 3. Strategy on the close, using only this candle and its past.
        signal, exit_long = _evaluate_close(strategy, signal_engine, candle, snapshots[index])
        if simulation.position is not None:
            exit_planned = exit_long
        elif signal is not None:
            if index + 1 < len(series):
                pending_entry = signal
            else:
                simulation.reject(signal, EntryRejectionReason.NO_NEXT_OPEN_IN_WINDOW, None)
        states.append(simulation.candle_state(candle))

    return BacktestResult(
        config=config,
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        strategy_config=strategy.config,
        signal_config=signal_engine.config,
        indicator_settings=indicator_settings,
        data_start=series[0].open_time,
        warmup_candle_count=warmup_count,
        trading_candle_count=len(series) - warmup_count,
        fills=tuple(simulation.fills),
        trades=tuple(simulation.trades),
        rejected_entries=tuple(simulation.rejections),
        open_position=simulation.position,
        final_cash=simulation.cash,
        realized_pnl=simulation.realized_pnl,
        candle_states=tuple(states),
    )


def _validate_series(
    config: BacktestConfig, candles: Sequence[OHLCVCandle]
) -> tuple[tuple[OHLCVCandle, ...], int]:
    """Return the series unchanged and its warm-up length, or raise; never sort or fill."""
    series = tuple(candles)
    if not series:
        raise BacktestInputError("The candle series is empty")
    expected = (config.instrument_id, config.source, config.timeframe)
    previous: OHLCVCandle | None = None
    for candle in series:
        moment = candle.open_time.isoformat()
        if not candle.is_final:
            raise BacktestInputError(f"Candle at {moment} is not finalized")
        if (candle.instrument_id, candle.source, candle.timeframe) != expected:
            raise BacktestInputError(
                f"Candle at {moment} does not belong to the configured instrument, source"
                " and timeframe"
            )
        if config.timeframe.interval_start(candle.open_time) != candle.open_time:
            raise BacktestInputError(
                f"Candle at {moment} is not aligned to {config.timeframe.value}"
            )
        if candle.volume <= 0:
            raise BacktestInputError(f"Candle at {moment} does not have a positive volume")
        if candle.open_time >= config.end:
            raise BacktestInputError(f"Candle at {moment} is not before the end of the window")
        if previous is not None and candle.open_time != previous.close_time:
            if candle.open_time <= previous.open_time:
                raise BacktestInputError(f"Candle at {moment} is duplicated or out of order")
            raise BacktestInputError(
                f"Candles are missing between {previous.close_time.isoformat()} and {moment}"
            )
        previous = candle
    if series[0].open_time > config.start:
        raise BacktestInputError("The candles do not cover the start of the window")
    if series[-1].close_time != config.end:
        raise BacktestInputError("The candles do not cover the end of the window")
    warmup_count = sum(1 for candle in series if candle.open_time < config.start)
    return series, warmup_count


def _snapshots(
    series: tuple[OHLCVCandle, ...], settings: IndicatorSettings
) -> tuple[IndicatorSnapshot, ...]:
    """Indicators computed once over the validated series, one snapshot per candle."""
    try:
        snapshots = compute_snapshots(series, settings).snapshots
    except IndicatorInputError as error:
        raise BacktestInputError(f"Indicators cannot be calculated: {error}") from error
    open_times = tuple(snapshot.open_time for snapshot in snapshots)
    if open_times != tuple(candle.open_time for candle in series):
        raise BacktestInputError("Indicator snapshots do not match the candle series")
    return snapshots


def _evaluate_close(
    strategy: Strategy,
    signal_engine: SignalEngine,
    candle: OHLCVCandle,
    snapshot: IndicatorSnapshot,
) -> tuple[Signal | None, bool]:
    """Signal (if any) and ``exit_long`` at the close of ``candle``."""
    with _run_errors(candle, SimulationPhase.CLOSE):
        strategy_input = StrategyInput(candle=candle, indicators=snapshot)
        evaluation = strategy.evaluate(strategy_input)
        outcome = signal_engine.generate(strategy_input, evaluation)
    signal = outcome.signal if outcome.status is SignalStatus.SIGNAL else None
    return signal, evaluation.exit_long is True


@contextmanager
def _run_errors(candle: OHLCVCandle, phase: SimulationPhase) -> Iterator[None]:
    """Turn calculation and validation errors into a ``BacktestRunError`` with context."""
    try:
        yield
    except (ArithmeticError, ValueError) as error:
        raise BacktestRunError(
            f"Calculation failed: {type(error).__name__}: {error}",
            candle_open_time=candle.open_time,
            phase=phase,
        ) from error


def _bid(price: Decimal, spread: Decimal) -> Decimal:
    with localcontext(exact_context()):
        return price * (1 - spread / 2)


def _ask(price: Decimal, spread: Decimal) -> Decimal:
    with localcontext(exact_context()):
        return price * (1 + spread / 2)


def _plus_fraction(value: Decimal, fraction: Decimal) -> Decimal:
    with localcontext(exact_context()):
        return value * (1 + fraction)


def _minus_fraction(value: Decimal, fraction: Decimal) -> Decimal:
    with localcontext(exact_context()):
        return value * (1 - fraction)


class _Simulation:
    """Cash, fills and the single LONG position of one run."""

    def __init__(self, config: BacktestConfig) -> None:
        self._config = config
        self._rules = config.assumptions
        self.cash: Decimal = config.starting_cash
        self.realized_pnl = Decimal(0)
        self.position: BacktestOpenPosition | None = None
        self.fills: list[BacktestFill] = []
        self.trades: list[BacktestTrade] = []
        self.rejections: list[BacktestEntryRejection] = []

    def reject(
        self, signal: Signal, reason: EntryRejectionReason, execution_open_time: datetime | None
    ) -> None:
        self.rejections.append(
            BacktestEntryRejection(
                signal=signal, reason=reason, execution_open_time=execution_open_time
            )
        )

    def attempt_entry(self, candle: OHLCVCandle, signal: Signal) -> None:
        """BUY at this open from the previous close signal; uses only the open price."""
        rules = self._rules
        desired = self._config.desired_quantity
        if signal.stop_loss < rules.price_step:
            self.reject(signal, EntryRejectionReason.STOP_BELOW_PRICE_STEP, candle.open_time)
            return
        with _run_errors(candle, SimulationPhase.OPEN):
            stop = round_to_step(signal.stop_loss, rules.price_step, RoundingDirection.DOWN)
            target = round_to_step(signal.take_profit, rules.price_step, RoundingDirection.DOWN)
            open_bid = _bid(candle.open, rules.spread_fraction)
            reference = _ask(candle.open, rules.spread_fraction)
            price = round_to_step(
                _plus_fraction(reference, rules.slippage_fraction),
                rules.price_step,
                RoundingDirection.UP,
            )
        if not stop < open_bid < target:
            self.reject(signal, EntryRejectionReason.LEVELS_NOT_AROUND_OPEN_BID, candle.open_time)
            return
        if not price < target:
            self.reject(signal, EntryRejectionReason.BUY_FILL_NOT_BELOW_TARGET, candle.open_time)
            return
        if desired < rules.quantity_step:
            self.reject(signal, EntryRejectionReason.QUANTITY_BELOW_STEP, candle.open_time)
            return
        with _run_errors(candle, SimulationPhase.OPEN):
            quantity = round_to_step(desired, rules.quantity_step, RoundingDirection.DOWN)
        if quantity < rules.minimum_base_quantity:
            self.reject(signal, EntryRejectionReason.MINIMUM_BASE_QUANTITY, candle.open_time)
            return
        with _run_errors(candle, SimulationPhase.OPEN):
            notional, fee, total_cost = entry_amounts(quantity, price, rules.taker_fee_rate)
        if notional < rules.minimum_quote_notional:
            self.reject(signal, EntryRejectionReason.MINIMUM_QUOTE_NOTIONAL, candle.open_time)
            return
        if total_cost > self.cash:
            self.reject(signal, EntryRejectionReason.INSUFFICIENT_CASH, candle.open_time)
            return
        with _run_errors(candle, SimulationPhase.OPEN):
            with localcontext(exact_context()):
                cash_change = -total_cost
                cash_after = self.cash + cash_change
            fill = BacktestFill(
                sequence=len(self.fills) + 1,
                side=TradeSide.BUY,
                phase=SimulationPhase.OPEN,
                reason=FillReason.ENTRY,
                candle_open_time=candle.open_time,
                signal_candle_open_time=signal.candle_open_time,
                reference_price=reference,
                price=price,
                quantity=quantity,
                notional=notional,
                fee=fee,
                cash_change=cash_change,
                cash_after=cash_after,
            )
            position = BacktestOpenPosition(
                entry_signal=signal,
                entry_fill=fill,
                stop_price=stop,
                target_price=target,
                desired_quantity=desired,
                quantity=quantity,
                total_entry_cost=total_cost,
            )
        self.fills.append(fill)
        self.cash = cash_after
        self.position = position

    def exit_at_open(self, candle: OHLCVCandle, *, exit_planned: bool) -> None:
        """A stop or target gap takes precedence over a planned strategy exit."""
        position = self._held()
        with _run_errors(candle, SimulationPhase.OPEN):
            open_bid = _bid(candle.open, self._rules.spread_fraction)
        if open_bid <= position.stop_price:
            self._sell(candle, SimulationPhase.OPEN, FillReason.STOP_GAP, open_bid)
        elif open_bid >= position.target_price:
            # No better gap fill: the target is the reference.
            self._sell(candle, SimulationPhase.OPEN, FillReason.TARGET_GAP, position.target_price)
        elif exit_planned:
            self._sell(candle, SimulationPhase.OPEN, FillReason.STRATEGY_EXIT, open_bid)

    def exit_intrabar(self, candle: OHLCVCandle) -> None:
        """Stop wins when both levels are reached: OHLCV has no intrabar order."""
        position = self._held()
        spread = self._rules.spread_fraction
        with _run_errors(candle, SimulationPhase.INTRABAR):
            low_bid = _bid(candle.low, spread)
            high_bid = _bid(candle.high, spread)
        if low_bid <= position.stop_price:
            self._sell(candle, SimulationPhase.INTRABAR, FillReason.STOP, position.stop_price)
        elif high_bid >= position.target_price:
            self._sell(candle, SimulationPhase.INTRABAR, FillReason.TARGET, position.target_price)

    def candle_state(self, candle: OHLCVCandle) -> BacktestCandleState:
        position = self.position
        quantity = Decimal(0)
        net_value: Decimal | None = None
        with _run_errors(candle, SimulationPhase.CLOSE):
            if position is not None:
                quantity = position.quantity
                rules = self._rules
                bid = _bid(candle.close, rules.spread_fraction)
                reference = _minus_fraction(bid, rules.slippage_fraction)
                price = round_to_step(reference, rules.price_step, RoundingDirection.DOWN)
                _, _, net_value, _ = exit_amounts(
                    quantity, price, rules.taker_fee_rate, position.total_entry_cost
                )
            with localcontext(exact_context()):
                equity = self.cash if net_value is None else self.cash + net_value
            state = BacktestCandleState(
                open_time=candle.open_time,
                close_time=candle.close_time,
                cash=self.cash,
                realized_pnl=self.realized_pnl,
                position_quantity=quantity,
                position_net_value=net_value,
                equity=equity,
            )
        return state

    def _held(self) -> BacktestOpenPosition:
        if self.position is None:
            raise RuntimeError("no position is held")
        return self.position

    def _sell(
        self,
        candle: OHLCVCandle,
        phase: SimulationPhase,
        reason: FillReason,
        reference: Decimal,
    ) -> None:
        """Close the full held quantity; a rule violation is a run error, never a skip."""
        position = self._held()
        rules = self._rules
        quantity = position.quantity
        with _run_errors(candle, phase):
            price = round_to_step(
                _minus_fraction(reference, rules.slippage_fraction),
                rules.price_step,
                RoundingDirection.DOWN,
            )
            notional, fee, proceeds, pnl = exit_amounts(
                quantity, price, rules.taker_fee_rate, position.total_entry_cost
            )
        if quantity < rules.minimum_base_quantity:
            raise BacktestRunError(
                f"Required {reason.value} exit of {quantity} is below the minimum base"
                f" quantity {rules.minimum_base_quantity}",
                candle_open_time=candle.open_time,
                phase=phase,
            )
        if notional < rules.minimum_quote_notional:
            raise BacktestRunError(
                f"Required {reason.value} exit of {quantity} at {price} has notional"
                f" {notional} below the minimum quote notional {rules.minimum_quote_notional}",
                candle_open_time=candle.open_time,
                phase=phase,
            )
        with _run_errors(candle, phase):
            with localcontext(exact_context()):
                cash_after = self.cash + proceeds
                realized_pnl = self.realized_pnl + pnl
            fill = BacktestFill(
                sequence=len(self.fills) + 1,
                side=TradeSide.SELL,
                phase=phase,
                reason=reason,
                candle_open_time=candle.open_time,
                signal_candle_open_time=position.entry_signal.candle_open_time,
                reference_price=reference,
                price=price,
                quantity=quantity,
                notional=notional,
                fee=fee,
                cash_change=proceeds,
                cash_after=cash_after,
            )
            trade = BacktestTrade(
                entry_signal=position.entry_signal,
                entry_fill=position.entry_fill,
                exit_fill=fill,
                stop_price=position.stop_price,
                target_price=position.target_price,
                desired_quantity=position.desired_quantity,
                quantity=quantity,
                total_entry_cost=position.total_entry_cost,
                net_exit_proceeds=proceeds,
                realized_pnl=pnl,
            )
        self.fills.append(fill)
        self.trades.append(trade)
        self.cash = cash_after
        self.realized_pnl = realized_pnl
        self.position = None
