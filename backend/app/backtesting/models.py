"""Typed configuration and results of the offline backtesting engine.

Every model is strict and immutable. Prices, quantities and cash amounts are finite
Decimals in the quote currency of the configuration; timestamps are UTC. Execution rules
and costs are static simulation assumptions supplied by the caller: they do not prove
historical market rules, order-book liquidity or account fees.
"""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import Field, SerializeAsAny, model_validator

from app.domain.market import DataSourceId, InstrumentId, TimeFrame, TradeSide
from app.domain.market.values import (
    AssetCode,
    DomainModel,
    FiniteDecimal,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.indicators import IndicatorSettings
from app.signals import Signal, SignalConfig
from app.strategies import StrategyConfig
from app.strategies.models import StrategyId, StrategyVersion

CostFraction = Annotated[Decimal, Field(ge=0, lt=1, allow_inf_nan=False)]
"""Cost as a Decimal fraction in ``[0, 1)``: ``0.0025`` means 0.25%."""


class AssumptionOrigin(StrEnum):
    """Where the execution assumptions of a backtest come from."""

    STATIC_SIMULATION = "static_simulation"
    """Fixed values chosen for the simulation; no evidence of historical rules or fees."""


class ExecutionAssumptions(DomainModel):
    """Static market rules and costs of one backtest; nothing has a default.

    ``spread_fraction`` is the full bid/ask spread as a fraction of the midpoint proxy,
    ``slippage_fraction`` is applied once per fill against the trader and
    ``taker_fee_rate`` is charged on the notional of both legs.
    """

    origin: AssumptionOrigin = AssumptionOrigin.STATIC_SIMULATION
    price_step: PositiveDecimal
    quantity_step: PositiveDecimal
    minimum_base_quantity: PositiveDecimal
    minimum_quote_notional: PositiveDecimal
    taker_fee_rate: CostFraction
    spread_fraction: CostFraction
    slippage_fraction: CostFraction


class BacktestConfig(DomainModel):
    """One instrument, source and timeframe, traded in the UTC window ``[start, end)``."""

    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    quote_asset: AssetCode
    start: UtcDatetime
    end: UtcDatetime
    starting_cash: PositiveDecimal
    desired_quantity: PositiveDecimal
    assumptions: ExecutionAssumptions

    @model_validator(mode="after")
    def _validate_window(self) -> Self:
        if self.start >= self.end:
            raise ValueError("start must be before end")
        for name, moment in (("start", self.start), ("end", self.end)):
            if self.timeframe.interval_start(moment) != moment:
                raise ValueError(f"{name} must be aligned to {self.timeframe.value}")
        return self


class SimulationPhase(StrEnum):
    """Processing phase within one candle: open actions, intrabar triggers, close."""

    OPEN = "open"
    INTRABAR = "intrabar"
    CLOSE = "close"


class FillReason(StrEnum):
    ENTRY = "entry"
    STRATEGY_EXIT = "strategy_exit"
    STOP_GAP = "stop_gap"
    TARGET_GAP = "target_gap"
    STOP = "stop"
    TARGET = "target"


_FILL_PHASES: dict[FillReason, SimulationPhase] = {
    FillReason.ENTRY: SimulationPhase.OPEN,
    FillReason.STRATEGY_EXIT: SimulationPhase.OPEN,
    FillReason.STOP_GAP: SimulationPhase.OPEN,
    FillReason.TARGET_GAP: SimulationPhase.OPEN,
    FillReason.STOP: SimulationPhase.INTRABAR,
    FillReason.TARGET: SimulationPhase.INTRABAR,
}


class EntryRejectionReason(StrEnum):
    NO_NEXT_OPEN_IN_WINDOW = "no_next_open_in_window"
    STOP_BELOW_PRICE_STEP = "stop_below_price_step"
    LEVELS_NOT_AROUND_OPEN_BID = "levels_not_around_open_bid"
    BUY_FILL_NOT_BELOW_TARGET = "buy_fill_not_below_target"
    QUANTITY_BELOW_STEP = "quantity_below_step"
    MINIMUM_BASE_QUANTITY = "minimum_base_quantity"
    MINIMUM_QUOTE_NOTIONAL = "minimum_quote_notional"
    INSUFFICIENT_CASH = "insufficient_cash"


class BacktestFill(DomainModel):
    """Simulated fill; never an order. Intrabar fills record the candle, not a tick time.

    ``reference_price`` is the ask (BUY) or the bid/trigger reference (SELL) before
    slippage; ``price`` is the step-rounded fill price. ``cash_change`` is
    ``-(notional + fee)`` for a BUY and ``notional - fee`` for a SELL.
    """

    sequence: Annotated[int, Field(ge=1)]
    side: TradeSide
    phase: SimulationPhase
    reason: FillReason
    candle_open_time: UtcDatetime
    signal_candle_open_time: UtcDatetime
    reference_price: PositiveDecimal
    price: PositiveDecimal
    quantity: PositiveDecimal
    notional: PositiveDecimal
    fee: NonNegativeDecimal
    cash_change: FiniteDecimal
    cash_after: NonNegativeDecimal

    @model_validator(mode="after")
    def _validate_fill(self) -> Self:
        if (self.side is TradeSide.BUY) != (self.reason is FillReason.ENTRY):
            raise ValueError("only an entry is a BUY")
        expected_phase = _FILL_PHASES[self.reason]
        if self.phase is not expected_phase:
            raise ValueError(f"a {self.reason.value} fill must have phase {expected_phase.value}")
        if self.signal_candle_open_time >= self.candle_open_time:
            raise ValueError("a fill must follow the candle of its entry signal")
        return self


class BacktestEntryRejection(DomainModel):
    """Entry attempt that expired without a fill; the signal is not retried."""

    signal: Signal
    reason: EntryRejectionReason
    # The open the entry was attempted at; None when there was no next open in the window.
    execution_open_time: UtcDatetime | None

    @model_validator(mode="after")
    def _validate_rejection(self) -> Self:
        without_open = self.reason is EntryRejectionReason.NO_NEXT_OPEN_IN_WINDOW
        if without_open != (self.execution_open_time is None):
            raise ValueError("execution_open_time is None only without a next open")
        return self


class BacktestOpenPosition(DomainModel):
    """LONG position still held at the end of the window; it is not closed fictitiously."""

    entry_signal: Signal
    entry_fill: BacktestFill
    stop_price: PositiveDecimal
    target_price: PositiveDecimal
    desired_quantity: PositiveDecimal
    quantity: PositiveDecimal
    total_entry_cost: PositiveDecimal


class BacktestTrade(DomainModel):
    """Closed LONG round trip. ``realized_pnl = net_exit_proceeds - total_entry_cost``."""

    entry_signal: Signal
    entry_fill: BacktestFill
    exit_fill: BacktestFill
    stop_price: PositiveDecimal
    target_price: PositiveDecimal
    desired_quantity: PositiveDecimal
    quantity: PositiveDecimal
    total_entry_cost: PositiveDecimal
    net_exit_proceeds: FiniteDecimal
    realized_pnl: FiniteDecimal


class BacktestCandleState(DomainModel):
    """Account state after the close of one trading candle.

    ``position_net_value`` is the estimated net sale value of an open position at the
    close bid, after SELL slippage, price-step rounding and fee. It is a valuation, not a
    fill, and books no cash. ``equity = cash + position_net_value``.
    """

    open_time: UtcDatetime
    close_time: UtcDatetime
    cash: NonNegativeDecimal
    realized_pnl: FiniteDecimal
    position_quantity: NonNegativeDecimal
    position_net_value: NonNegativeDecimal | None
    equity: NonNegativeDecimal

    @model_validator(mode="after")
    def _validate_state(self) -> Self:
        if (self.position_quantity == 0) != (self.position_net_value is None):
            raise ValueError("position_net_value is None exactly when no position is held")
        return self


class BacktestResult(DomainModel):
    """Chronological simulation outcome. No returns, drawdown or performance report."""

    config: BacktestConfig
    strategy_id: StrategyId
    strategy_version: StrategyVersion
    strategy_config: SerializeAsAny[StrategyConfig]
    signal_config: SignalConfig
    indicator_settings: IndicatorSettings
    # Open time of the first supplied candle, including the warm-up.
    data_start: UtcDatetime
    warmup_candle_count: Annotated[int, Field(ge=0)]
    trading_candle_count: Annotated[int, Field(ge=1)]
    fills: tuple[BacktestFill, ...]
    trades: tuple[BacktestTrade, ...]
    rejected_entries: tuple[BacktestEntryRejection, ...]
    open_position: BacktestOpenPosition | None
    final_cash: NonNegativeDecimal
    realized_pnl: FiniteDecimal
    candle_states: tuple[BacktestCandleState, ...]
