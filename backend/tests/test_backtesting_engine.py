"""Deterministic offline backtest tests (no network, database, exchange or clock).

Execution boundaries use a scripted strategy with the real indicator engine, the real
signal engine and tiny indicator periods, so signal levels are predictable: a candle with
high 101 and low 99 after a close of 100 has atr_14 = 2, which gives stop-loss 97.0 and
take-profit 106.00 for a close of 100 with the default signal settings.

Default costs: price step 0.01, quantity step 0.001, taker fee 0.25%, full spread 0.2%
and slippage 0.1%. A BUY at an open of 100 has ask 100.100, fill 100.2001 rounded up to
100.21; the desired 1.2345 is rounded down to 1.234.
"""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Context, Decimal, getcontext, localcontext
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.backtesting import (
    AssumptionOrigin,
    BacktestConfig,
    BacktestInputError,
    BacktestResult,
    BacktestRunError,
    EntryRejectionReason,
    ExecutionAssumptions,
    FillReason,
    SimulationPhase,
    run_backtest,
)
from app.domain.market import (
    InstrumentId,
    InvalidTradingValueError,
    OHLCVCandle,
    TimeFrame,
    TradeSide,
)
from app.domain.market.values import UtcDatetime
from app.indicators import DEFAULT_INDICATOR_SETTINGS, IndicatorSettings, compute_snapshots
from app.signals import SUPPORTING_INDICATORS, Signal, SignalConfig, SignalEngine, SignalStatus
from app.strategies import (
    ConditionResult,
    EmaTrendRsiStrategy,
    EvaluationStatus,
    StrategyConfig,
    StrategyDirection,
    StrategyEvaluation,
    StrategyInput,
)

D = Decimal
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "test-source"
WARMUP = 3

# Every supporting indicator exists from the third candle on; atr_14 is the true range.
TINY = IndicatorSettings(
    ema_fast=1,
    ema_medium=2,
    ema_slow=3,
    rsi_period=1,
    macd_fast=1,
    macd_slow=2,
    macd_signal=1,
    atr_period=1,
    bollinger_period=1,
    volume_sma_period=1,
    warmup_intervals=0,
)

RULES: dict[str, Any] = {
    "price_step": D("0.01"),
    "quantity_step": D("0.001"),
    "minimum_base_quantity": D("0.001"),
    "minimum_quote_notional": D("5"),
    "taker_fee_rate": D("0.0025"),
    "spread_fraction": D("0.002"),
    "slippage_fraction": D("0.001"),
}

ENTRY_COST = D("123.96828785")
CASH_AFTER_ENTRY = D("876.03171215")


def minute(index: int) -> datetime:
    return T0 + timedelta(minutes=index)


def bar(
    index: int,
    open_: Decimal | str = "100",
    high: Decimal | str = "101",
    low: Decimal | str = "99",
    close: Decimal | str = "100",
    *,
    volume: str = "1",
    **overrides: Any,
) -> OHLCVCandle:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": TimeFrame.M1,
        "open_time": minute(index),
        "close_time": minute(index + 1),
        "open": D(open_),
        "high": D(high),
        "low": D(low),
        "close": D(close),
        "volume": D(volume),
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


def flat(count: int) -> list[OHLCVCandle]:
    return [bar(index) for index in range(count)]


def assumptions(**changes: Any) -> ExecutionAssumptions:
    return ExecutionAssumptions(**(RULES | changes))


def make_config(
    candles: Sequence[OHLCVCandle],
    *,
    start: int | datetime = WARMUP,
    end: int | datetime | None = None,
    **changes: Any,
) -> BacktestConfig:
    if end is None:
        end = candles[-1].close_time
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "source": SOURCE,
        "timeframe": TimeFrame.M1,
        "quote_asset": "EUR",
        "start": start if isinstance(start, datetime) else minute(start),
        "end": end if isinstance(end, datetime) else minute(end),
        "starting_cash": D("1000"),
        "desired_quantity": D("1.2345"),
        "assumptions": assumptions(),
    }
    return BacktestConfig(**(values | changes))


class ScriptedConfig(StrategyConfig):
    long_at: tuple[UtcDatetime, ...] = ()
    exit_at: tuple[UtcDatetime, ...] = ()


class ScriptedStrategy:
    """Real ``Strategy`` contract with scripted LONG and ``exit_long`` decisions."""

    def __init__(
        self,
        *,
        long_at: tuple[datetime, ...] = (),
        exit_at: tuple[datetime, ...] = (),
        timeframes: tuple[TimeFrame, ...] = (TimeFrame.M1,),
    ) -> None:
        self._config = ScriptedConfig(long_at=long_at, exit_at=exit_at)
        self._timeframes = timeframes

    @property
    def strategy_id(self) -> str:
        return "scripted_test"

    @property
    def version(self) -> str:
        return "0.1.0"

    @property
    def supported_timeframes(self) -> tuple[TimeFrame, ...]:
        return self._timeframes

    @property
    def required_indicators(self) -> tuple[str, ...]:
        return SUPPORTING_INDICATORS

    @property
    def config(self) -> ScriptedConfig:
        return self._config

    def evaluate(self, strategy_input: StrategyInput) -> StrategyEvaluation:
        candle = strategy_input.candle
        common: dict[str, Any] = {
            "strategy_id": self.strategy_id,
            "strategy_version": self.version,
            "config": self._config,
            "instrument_id": candle.instrument_id,
            "source": candle.source,
            "timeframe": candle.timeframe,
            "candle_open_time": candle.open_time,
            "candle_close_time": candle.close_time,
        }
        snapshot = strategy_input.indicators
        if any(getattr(snapshot, name) is None for name in SUPPORTING_INDICATORS):
            return StrategyEvaluation(
                **common,
                status=EvaluationStatus.INSUFFICIENT_DATA,
                direction=StrategyDirection.NONE,
                exit_long=None,
                explanation="Scripted test strategy: indicators missing.",
            )
        is_long = candle.open_time in self._config.long_at
        exit_long = candle.open_time in self._config.exit_at
        return StrategyEvaluation(
            **common,
            status=EvaluationStatus.EVALUATED,
            direction=StrategyDirection.LONG if is_long else StrategyDirection.NONE,
            entry_conditions=(ConditionResult(name="scripted_entry", passed=is_long),),
            exit_conditions=(ConditionResult(name="scripted_exit", passed=exit_long),),
            exit_long=exit_long,
            explanation="Scripted test strategy.",
        )


def run(
    candles: Sequence[OHLCVCandle],
    *,
    long_at: Sequence[int] = (),
    exit_at: Sequence[int] = (),
    start: int = WARMUP,
    **changes: Any,
) -> BacktestResult:
    strategy = ScriptedStrategy(
        long_at=tuple(minute(index) for index in long_at),
        exit_at=tuple(minute(index) for index in exit_at),
    )
    config = make_config(candles, start=start, **changes)
    return run_backtest(config, candles, strategy=strategy, indicator_settings=TINY)


def assert_invariants(result: BacktestResult) -> None:
    """Cash, PnL, equity and step invariants, checked at generous precision."""
    rules = result.config.assumptions
    with localcontext(Context(prec=100)):
        cash = result.config.starting_cash
        for number, fill in enumerate(result.fills, start=1):
            assert fill.sequence == number
            assert fill.notional == fill.quantity * fill.price
            assert fill.fee == fill.notional * rules.taker_fee_rate
            assert fill.price % rules.price_step == 0
            assert fill.quantity % rules.quantity_step == 0
            if fill.side is TradeSide.BUY:
                assert fill.cash_change == -(fill.notional + fill.fee)
            else:
                assert fill.cash_change == fill.notional - fill.fee
            cash += fill.cash_change
            assert fill.cash_after == cash
        times = [fill.candle_open_time for fill in result.fills]
        assert times == sorted(times)
        assert result.final_cash == cash
        realized = sum((trade.realized_pnl for trade in result.trades), D(0))
        assert result.realized_pnl == realized
        for trade in result.trades:
            assert trade.total_entry_cost == -trade.entry_fill.cash_change
            assert trade.net_exit_proceeds == trade.exit_fill.cash_change
            assert trade.realized_pnl == trade.net_exit_proceeds - trade.total_entry_cost
        open_cost = D(0)
        if result.open_position is not None:
            open_cost = result.open_position.total_entry_cost
        assert result.final_cash == result.config.starting_cash + realized - open_cost
        assert len(result.candle_states) == result.trading_candle_count
        for state in result.candle_states:
            value = D(0) if state.position_net_value is None else state.position_net_value
            assert state.equity == state.cash + value
        last = result.candle_states[-1]
        assert last.cash == result.final_cash
        assert last.realized_pnl == result.realized_pnl


def zigzag(count: int) -> list[OHLCVCandle]:
    """Up 3, down 2 per pair of candles: a steady uptrend with RSI near 60, a small
    positive MACD histogram after up candles and higher volume on up candles."""
    candles: list[OHLCVCandle] = []
    previous = D(100)
    for index in range(count):
        close = D(100 + index // 2) if index % 2 == 0 else D(103 + index // 2)
        high = max(previous, close) + D("0.5")
        low = min(previous, close) - D("0.5")
        volume = "12" if index % 2 else "8"
        candles.append(bar(index, previous, high, low, close, volume=volume))
        previous = close
    return candles


def test_real_chain_recomputes_ema_trend_rsi_signals_and_fills_next_open() -> None:
    candles = zigzag(80)
    config = make_config(candles, start=40, starting_cash=D("10000"), desired_quantity=D("1"))

    result = run_backtest(config, candles)

    # Independent chain: indicators once over all candles, then the baseline strategy and
    # the real signal engine on every trading candle.
    snapshots = compute_snapshots(candles).snapshots
    strategy = EmaTrendRsiStrategy()
    engine = SignalEngine()
    signals: dict[datetime, Signal] = {}
    for index in range(40, 80):
        strategy_input = StrategyInput(candle=candles[index], indicators=snapshots[index])
        outcome = engine.generate(strategy_input, strategy.evaluate(strategy_input))
        if outcome.status is SignalStatus.SIGNAL:
            assert outcome.signal is not None
            signals[candles[index].open_time] = outcome.signal
    assert signals, "the fixture must produce at least one ema_trend_rsi signal"
    first = min(signals)
    assert first < candles[-1].open_time

    assert result.strategy_id == "ema_trend_rsi"
    assert result.strategy_version == "1.0.0"
    assert result.strategy_config == strategy.config
    assert result.signal_config == SignalConfig()
    assert result.indicator_settings == DEFAULT_INDICATOR_SETTINGS
    assert result.warmup_candle_count == 40
    assert result.trading_candle_count == 40

    entry = result.fills[0]
    assert entry.side is TradeSide.BUY
    assert entry.signal_candle_open_time == first
    assert entry.candle_open_time == first + timedelta(minutes=1)
    next_candle = candles[(first - T0) // timedelta(minutes=1) + 1]
    with localcontext(Context(prec=100)):
        ask = next_candle.open * D("1.001")
        assert entry.reference_price == ask
        assert entry.price == (ask * D("1.001")).quantize(D("0.01"), rounding=ROUND_CEILING)

    entries = [(trade.entry_signal, trade.entry_fill) for trade in result.trades]
    if result.open_position is not None:
        entries.append((result.open_position.entry_signal, result.open_position.entry_fill))
    assert entries
    for signal, fill in entries:
        assert signals[signal.candle_open_time] == signal
        assert fill.signal_candle_open_time == signal.candle_open_time
        assert fill.candle_open_time == signal.candle_close_time
    for rejection in result.rejected_entries:
        assert signals[rejection.signal.candle_open_time] == rejection.signal
    assert_invariants(result)


def test_warmup_candles_produce_no_transactions() -> None:
    result = run(flat(8), long_at=(0, 1, 2))

    assert result.warmup_candle_count == 3
    assert result.trading_candle_count == 5
    assert result.fills == ()
    assert result.trades == ()
    assert result.rejected_entries == ()
    assert result.open_position is None
    assert [state.open_time for state in result.candle_states] == [
        minute(index) for index in range(3, 8)
    ]
    assert all(state.cash == D("1000") for state in result.candle_states)
    assert all(state.equity == D("1000") for state in result.candle_states)
    assert_invariants(result)


def test_insufficient_warmup_gives_no_entry() -> None:
    result = run(flat(6), long_at=(0, 1), start=0)

    assert result.warmup_candle_count == 0
    assert result.fills == ()
    assert result.rejected_entries == ()

    # Once every indicator exists, the same script does enter.
    warmed = run(flat(6), long_at=(0, 1, 2), start=0)
    assert warmed.fills[0].signal_candle_open_time == minute(2)
    assert warmed.fills[0].candle_open_time == minute(3)


def test_close_signal_fills_next_open_with_exact_costs_and_stays_open() -> None:
    result = run(flat(7), long_at=(3,))

    (entry,) = result.fills
    assert entry.sequence == 1
    assert entry.side is TradeSide.BUY
    assert entry.phase is SimulationPhase.OPEN
    assert entry.reason is FillReason.ENTRY
    assert entry.signal_candle_open_time == minute(3)
    assert entry.candle_open_time == minute(4)
    assert entry.reference_price == D("100.100")
    assert entry.price == D("100.21")
    assert entry.quantity == D("1.234")
    assert entry.notional == D("123.65914")
    assert entry.fee == D("0.30914785")
    assert entry.cash_change == -ENTRY_COST
    assert entry.cash_after == CASH_AFTER_ENTRY

    position = result.open_position
    assert position is not None
    assert position.entry_signal.reference_entry_price == D("100")
    assert position.entry_signal.stop_loss == D("97.0")
    assert position.entry_signal.take_profit == D("106.00")
    assert position.stop_price == D("97.00")
    assert position.target_price == D("106.00")
    assert position.desired_quantity == D("1.2345")
    assert position.quantity == D("1.234")
    assert position.entry_fill == entry
    assert position.total_entry_cost == ENTRY_COST

    # No fictitious closing SELL: the open position is reported separately.
    assert result.trades == ()
    assert result.final_cash == CASH_AFTER_ENTRY
    assert result.realized_pnl == 0
    signal_state, *held_states = result.candle_states
    assert signal_state.cash == D("1000")
    assert signal_state.equity == D("1000")
    assert signal_state.position_net_value is None
    for state in held_states:
        # Close 100: bid 99.900, minus slippage 99.8001, rounded down to 99.80.
        assert state.cash == CASH_AFTER_ENTRY
        assert state.position_quantity == D("1.234")
        assert state.position_net_value == D("122.845317")
        assert state.equity == D("998.87702915")
        assert state.realized_pnl == 0
    assert_invariants(result)


def test_last_signal_without_next_candle_is_not_filled() -> None:
    result = run(flat(6), long_at=(5,))

    assert result.fills == ()
    (rejection,) = result.rejected_entries
    assert rejection.reason is EntryRejectionReason.NO_NEXT_OPEN_IN_WINDOW
    assert rejection.execution_open_time is None
    assert rejection.signal.candle_open_time == minute(5)
    assert result.final_cash == D("1000")


def test_entry_fill_ignores_high_low_close_and_volume_of_the_execution_candle() -> None:
    calm = flat(7)
    wild = flat(7)
    wild[4] = bar(4, "100", "107", "97", "98", volume="5")

    calm_result = run(calm, long_at=(3,))
    wild_result = run(wild, long_at=(3,))

    assert calm_result.fills[0] == wild_result.fills[0]
    assert calm_result.open_position is not None
    assert calm_result.trades == ()
    # The intrabar outcome of the entry candle does change: both levels are reached.
    (trade,) = wild_result.trades
    assert trade.exit_fill.reason is FillReason.STOP
    assert trade.exit_fill.phase is SimulationPhase.INTRABAR
    assert trade.exit_fill.candle_open_time == minute(4)
    assert_invariants(calm_result)
    assert_invariants(wild_result)


def test_future_candles_do_not_change_earlier_decisions_or_fills() -> None:
    base = flat(10)
    changed = flat(10)
    changed[6] = bar(6, "96", "96.5", "95.5", "96")
    changed[7] = bar(7, "110", "111", "109", "110")
    changed[9] = bar(9, "100", "107", "97", "100", volume="9")

    base_result = run(base, long_at=(3, 7), exit_at=(5,))
    changed_result = run(changed, long_at=(3, 7), exit_at=(5,))

    cut = minute(6)
    earlier_base = [fill for fill in base_result.fills if fill.candle_open_time < cut]
    earlier_changed = [fill for fill in changed_result.fills if fill.candle_open_time < cut]
    assert earlier_base == earlier_changed
    assert len(earlier_base) == 1
    assert base_result.candle_states[:3] == changed_result.candle_states[:3]
    assert base_result.fills != changed_result.fills
    assert_invariants(base_result)
    assert_invariants(changed_result)


def test_target_within_candle_closes_with_exact_costs_and_pnl() -> None:
    candles = flat(7)
    candles[5] = bar(5, "100", "107", "99", "100")

    result = run(candles, long_at=(3,))

    entry, exit_ = result.fills
    assert exit_.sequence == 2
    assert exit_.side is TradeSide.SELL
    assert exit_.phase is SimulationPhase.INTRABAR
    assert exit_.reason is FillReason.TARGET
    assert exit_.candle_open_time == minute(5)
    assert exit_.signal_candle_open_time == minute(3)
    # The target is already on the bid side: only slippage, then rounding down.
    assert exit_.reference_price == D("106.00")
    assert exit_.price == D("105.89")
    assert exit_.quantity == D("1.234")
    assert exit_.notional == D("130.66826")
    assert exit_.fee == D("0.32667065")
    assert exit_.cash_change == D("130.34158935")
    assert exit_.cash_after == D("1006.3733015")

    (trade,) = result.trades
    assert trade.entry_fill == entry
    assert trade.exit_fill == exit_
    assert trade.total_entry_cost == ENTRY_COST
    assert trade.net_exit_proceeds == D("130.34158935")
    assert trade.realized_pnl == D("6.3733015")
    assert result.open_position is None
    assert result.final_cash == D("1006.3733015")
    assert result.realized_pnl == D("6.3733015")
    exit_state = result.candle_states[2]
    assert exit_state.open_time == minute(5)
    assert exit_state.position_quantity == 0
    assert exit_state.position_net_value is None
    assert exit_state.equity == D("1006.3733015")
    assert_invariants(result)


@pytest.mark.parametrize("exit_at", [(), (4,)], ids=["held", "exit_planned"])
def test_stop_gap_fills_from_open_bid(exit_at: tuple[int, ...]) -> None:
    candles = flat(7)
    candles[5] = bar(5, "96", "96.5", "95.5", "96")

    result = run(candles, long_at=(3,), exit_at=exit_at)

    (trade,) = result.trades
    fill = trade.exit_fill
    assert fill.phase is SimulationPhase.OPEN
    assert fill.reason is FillReason.STOP_GAP
    assert fill.candle_open_time == minute(5)
    # Open bid 96 * 0.999 = 95.904 is the reference; no spread is applied again.
    assert fill.reference_price == D("95.904")
    assert fill.price == D("95.80")
    assert fill.notional == D("118.2172")
    assert fill.fee == D("0.295543")
    assert fill.cash_change == D("117.921657")
    assert trade.realized_pnl == D("-6.04663085")
    assert result.final_cash == D("993.95336915")
    assert_invariants(result)


@pytest.mark.parametrize("exit_at", [(), (4,)], ids=["held", "exit_planned"])
def test_target_gap_fills_from_target_not_from_better_open(exit_at: tuple[int, ...]) -> None:
    candles = flat(7)
    candles[5] = bar(5, "110", "111", "109", "110")

    result = run(candles, long_at=(3,), exit_at=exit_at)

    (trade,) = result.trades
    fill = trade.exit_fill
    assert fill.phase is SimulationPhase.OPEN
    assert fill.reason is FillReason.TARGET_GAP
    assert fill.reference_price == D("106.00")
    assert fill.price == D("105.89")
    assert trade.realized_pnl == D("6.3733015")
    assert_invariants(result)


def test_stop_wins_when_stop_and_target_are_reached_in_one_candle() -> None:
    candles = flat(7)
    candles[5] = bar(5, "100", "107", "97", "100")

    result = run(candles, long_at=(3,))

    (trade,) = result.trades
    fill = trade.exit_fill
    assert fill.phase is SimulationPhase.INTRABAR
    assert fill.reason is FillReason.STOP
    assert fill.reference_price == D("97.00")
    assert fill.price == D("96.90")
    assert fill.notional == D("119.5746")
    assert fill.fee == D("0.2989365")
    assert trade.net_exit_proceeds == D("119.2756635")
    assert trade.realized_pnl == D("-4.69262435")
    assert result.final_cash == D("995.30737565")
    assert_invariants(result)


def test_exit_long_sells_everything_at_the_next_open_bid() -> None:
    result = run(flat(7), long_at=(3,), exit_at=(4,))

    (trade,) = result.trades
    fill = trade.exit_fill
    assert fill.phase is SimulationPhase.OPEN
    assert fill.reason is FillReason.STRATEGY_EXIT
    assert fill.candle_open_time == minute(5)
    assert fill.reference_price == D("99.900")
    assert fill.price == D("99.80")
    assert fill.quantity == D("1.234")
    assert fill.notional == D("123.1532")
    assert fill.fee == D("0.307883")
    assert trade.net_exit_proceeds == D("122.845317")
    assert trade.realized_pnl == D("-1.12297085")
    assert result.final_cash == D("998.87702915")
    assert_invariants(result)


def test_no_pyramiding_and_no_reentry_on_the_exit_open() -> None:
    result = run(flat(9), long_at=(3, 4, 5), exit_at=(4,))

    assert [(fill.side, fill.reason, fill.candle_open_time) for fill in result.fills] == [
        (TradeSide.BUY, FillReason.ENTRY, minute(4)),
        (TradeSide.SELL, FillReason.STRATEGY_EXIT, minute(5)),
        (TradeSide.BUY, FillReason.ENTRY, minute(6)),
    ]
    # The LONG signal at 4 (position held) is ignored; the new entry needs the close at 5.
    assert result.fills[2].signal_candle_open_time == minute(5)
    assert result.rejected_entries == ()
    assert result.open_position is not None
    assert_invariants(result)


def test_new_signal_on_the_close_of_the_exit_candle_enters_next_open() -> None:
    candles = flat(8)
    candles[5] = bar(5, "100", "107", "99", "100")

    result = run(candles, long_at=(3, 5))

    assert [fill.reason for fill in result.fills] == [
        FillReason.ENTRY,
        FillReason.TARGET,
        FillReason.ENTRY,
    ]
    assert result.fills[2].candle_open_time == minute(6)
    assert result.fills[2].signal_candle_open_time == minute(5)
    assert_invariants(result)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"desired_quantity": D("0.0009")}, EntryRejectionReason.QUANTITY_BELOW_STEP),
        (
            {
                "desired_quantity": D("0.0019"),
                "assumptions": assumptions(minimum_base_quantity=D("0.002")),
            },
            EntryRejectionReason.MINIMUM_BASE_QUANTITY,
        ),
        (
            {"assumptions": assumptions(minimum_quote_notional=D("123.65915"))},
            EntryRejectionReason.MINIMUM_QUOTE_NOTIONAL,
        ),
        ({"starting_cash": D("123.65914")}, EntryRejectionReason.INSUFFICIENT_CASH),
        ({"starting_cash": D("123.96828784")}, EntryRejectionReason.INSUFFICIENT_CASH),
        (
            {"assumptions": assumptions(price_step=D("100"))},
            EntryRejectionReason.STOP_BELOW_PRICE_STEP,
        ),
    ],
    ids=[
        "quantity_below_step",
        "minimum_base_quantity",
        "minimum_quote_notional",
        "cash_covers_notional_not_fee",
        "cash_one_unit_short",
        "stop_below_price_step",
    ],
)
def test_entry_rejections_at_market_rule_boundaries(
    changes: dict[str, Any], reason: EntryRejectionReason
) -> None:
    result = run(flat(7), long_at=(3,), **changes)

    assert result.fills == ()
    assert result.open_position is None
    (rejection,) = result.rejected_entries
    assert rejection.reason is reason
    assert rejection.execution_open_time == minute(4)
    assert rejection.signal.candle_open_time == minute(3)
    assert result.final_cash == result.config.starting_cash
    assert_invariants(result)


@pytest.mark.parametrize(
    "changes",
    [
        {
            "desired_quantity": D("0.002"),
            "assumptions": assumptions(
                minimum_base_quantity=D("0.002"), minimum_quote_notional=D("0.2")
            ),
        },
        {"assumptions": assumptions(minimum_quote_notional=D("123.65914"))},
        {"starting_cash": ENTRY_COST},
    ],
    ids=["minimum_base_quantity", "minimum_quote_notional", "cash_including_fee"],
)
def test_entry_is_accepted_exactly_at_market_rule_boundaries(changes: dict[str, Any]) -> None:
    result = run(flat(7), long_at=(3,), **changes)

    assert result.rejected_entries == ()
    assert len(result.fills) == 1
    assert result.open_position is not None
    assert_invariants(result)


def test_entry_with_starting_cash_equal_to_cost_leaves_zero_cash() -> None:
    result = run(flat(7), long_at=(3,), starting_cash=ENTRY_COST)

    assert result.final_cash == 0
    assert result.candle_states[-1].equity == D("122.845317")


@pytest.mark.parametrize(
    ("execution_candle", "reason"),
    [
        (bar(4, "96", "96.5", "95.5", "96"), EntryRejectionReason.LEVELS_NOT_AROUND_OPEN_BID),
        (
            bar(4, "106.2", "106.5", "106", "106.2"),
            EntryRejectionReason.LEVELS_NOT_AROUND_OPEN_BID,
        ),
        (
            bar(4, "105.9", "106", "105.5", "105.9"),
            EntryRejectionReason.BUY_FILL_NOT_BELOW_TARGET,
        ),
    ],
    ids=["open_bid_below_stop", "open_bid_above_target", "buy_fill_not_below_target"],
)
def test_entry_rejected_when_levels_do_not_surround_the_open(
    execution_candle: OHLCVCandle, reason: EntryRejectionReason
) -> None:
    candles = flat(7)
    candles[4] = execution_candle

    result = run(candles, long_at=(3,))

    assert result.fills == ()
    (rejection,) = result.rejected_entries
    assert rejection.reason is reason
    assert rejection.execution_open_time == minute(4)


def test_required_exit_that_breaks_market_rules_is_a_run_error() -> None:
    candles = flat(7)
    candles[5] = bar(5, "100", "101", "97", "100")

    with pytest.raises(BacktestRunError, match="minimum quote notional") as caught:
        run(candles, long_at=(3,), assumptions=assumptions(minimum_quote_notional=D("120")))

    assert caught.value.candle_open_time == minute(5)
    assert caught.value.phase is SimulationPhase.INTRABAR


def test_unrepresentable_step_rounding_is_a_run_error() -> None:
    with pytest.raises(BacktestRunError) as caught:
        run(flat(7), long_at=(3,), assumptions=assumptions(price_step=D("1E-70")))

    assert caught.value.candle_open_time == minute(4)
    assert caught.value.phase is SimulationPhase.OPEN
    assert isinstance(caught.value.__cause__, InvalidTradingValueError)


def test_result_is_independent_of_the_global_decimal_context() -> None:
    candles = flat(7)
    candles[5] = bar(5, "100", "107", "99", "100")
    expected = run(candles, long_at=(3,))

    with localcontext(Context(prec=3, rounding=ROUND_DOWN)) as context:
        actual = run(candles, long_at=(3,))
        assert getcontext() is context
        assert context.prec == 3
        assert context.rounding == ROUND_DOWN

    assert actual == expected
    assert actual.final_cash == D("1006.3733015")


def _replaced(index: int, candle: OHLCVCandle) -> list[OHLCVCandle]:
    candles = flat(8)
    candles[index] = candle
    return candles


def _without(index: int) -> list[OHLCVCandle]:
    candles = flat(8)
    del candles[index]
    return candles


def _duplicated(index: int) -> list[OHLCVCandle]:
    candles = flat(8)
    candles.insert(index, candles[index])
    return candles


def _swapped(index: int) -> list[OHLCVCandle]:
    candles = flat(8)
    candles[index], candles[index + 1] = candles[index + 1], candles[index]
    return candles


INVALID_SERIES: dict[str, Callable[[], list[OHLCVCandle]]] = {
    "empty": lambda: [],
    "gap_in_window": lambda: _without(5),
    "gap_in_warmup": lambda: _without(1),
    "duplicate": lambda: _duplicated(4),
    "unordered": lambda: _swapped(4),
    "not_final": lambda: _replaced(4, bar(4, is_final=False)),
    "other_instrument": lambda: _replaced(4, bar(4, instrument_id=ETH)),
    "other_source": lambda: _replaced(4, bar(4, source="other-source")),
    "other_timeframe": lambda: _replaced(4, bar(4, timeframe=TimeFrame.M5, close_time=minute(9))),
    "zero_volume": lambda: _replaced(4, bar(4, volume="0")),
    "candle_after_end": lambda: flat(9),
    "start_not_covered": lambda: flat(8)[4:],
    "end_not_covered": lambda: flat(7),
}


@pytest.mark.parametrize("name", sorted(INVALID_SERIES))
def test_invalid_series_is_rejected_without_sorting_or_filling(name: str) -> None:
    candles = INVALID_SERIES[name]()
    config = make_config(flat(8), end=8)

    with pytest.raises(BacktestInputError):
        run_backtest(config, candles, strategy=ScriptedStrategy(), indicator_settings=TINY)


def test_timeframe_not_supported_by_the_strategy_is_rejected() -> None:
    candles = [
        bar(index * 5, timeframe=TimeFrame.M5, close_time=minute(index * 5 + 5))
        for index in range(4)
    ]
    config = make_config(candles, start=5, timeframe=TimeFrame.M5)

    with pytest.raises(BacktestInputError, match="does not support"):
        run_backtest(config, candles)


def test_candles_not_on_timeframe_boundaries_are_rejected() -> None:
    candles = [
        bar(index * 5 + 1, timeframe=TimeFrame.M5, close_time=minute(index * 5 + 6))
        for index in range(3)
    ]
    config = make_config(candles, start=5, end=15, timeframe=TimeFrame.M5)
    strategy = ScriptedStrategy(timeframes=(TimeFrame.M5,))

    with pytest.raises(BacktestInputError, match="not aligned"):
        run_backtest(config, candles, strategy=strategy, indicator_settings=TINY)


def test_assumptions_are_static_simulation_assumptions() -> None:
    assert assumptions().origin is AssumptionOrigin.STATIC_SIMULATION


@pytest.mark.parametrize(
    "changes",
    [
        {"taker_fee_rate": D("1")},
        {"spread_fraction": D("-0.001")},
        {"slippage_fraction": 0.001},
        {"price_step": D("0")},
        {"minimum_quote_notional": D("NaN")},
        {"quantity_step": D("Infinity")},
    ],
)
def test_invalid_assumptions_are_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        assumptions(**changes)


@pytest.mark.parametrize("missing", sorted(RULES))
def test_costs_and_rules_have_no_implicit_defaults(missing: str) -> None:
    values = {name: value for name, value in RULES.items() if name != missing}

    with pytest.raises(ValidationError):
        ExecutionAssumptions(**values)


@pytest.mark.parametrize(
    "changes",
    [
        {"start": minute(8), "end": minute(8)},
        {"start": minute(8), "end": minute(5)},
        {"timeframe": TimeFrame.M5},
        {"starting_cash": D("0")},
        {"desired_quantity": D("-1")},
        {"starting_cash": 1000},
        {"start": datetime(2026, 1, 5, 10, 3)},
    ],
    ids=[
        "empty_window",
        "reversed_window",
        "window_not_aligned",
        "zero_cash",
        "negative_quantity",
        "int_cash",
        "naive_start",
    ],
)
def test_invalid_config_is_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_config(flat(8), **changes)
