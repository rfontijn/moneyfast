"""Offline tests of the backtest performance report (no network, database or clock).

Real results come from ``run_backtest`` with the scripted-strategy fixtures of the engine
tests; their amounts are documented there. Synthetic results for trade statistics and
drawdown series are consistent copies of real results without positions.
"""

import json
from collections.abc import Callable, Sequence
from decimal import ROUND_DOWN, Context, Decimal, localcontext
from typing import Any

import pytest
from test_backtesting_engine import ENTRY_COST, bar, flat, make_config, minute, run, zigzag

from app.backtesting import (
    BacktestReportError,
    BacktestResult,
    EntryRejectionReason,
    build_performance_report,
    run_backtest,
)
from app.strategies import EmaTrendRsiConfig

D = Decimal
RATIO = Context(prec=34)


def target_result() -> BacktestResult:
    """Entry at the open of minute 4, target exit within minute 5: PnL 6.3733015."""
    candles = flat(7)
    candles[5] = bar(5, "100", "107", "99", "100")
    return run(candles, long_at=(3,))


def win_and_loss_result() -> BacktestResult:
    """Target trade (+6.3733015), then a stop trade within minute 8 (-4.69262435)."""
    candles = flat(10)
    candles[5] = bar(5, "100", "107", "99", "100")
    candles[8] = bar(8, "100", "101", "96", "100")
    return run(candles, long_at=(3, 6))


def open_result() -> BacktestResult:
    """Entry at the open of minute 4, still open at the end (minute 7)."""
    return run(flat(7), long_at=(3,))


def synthetic(
    equities: Sequence[str],
    *,
    pnls: Sequence[str] | None = None,
    starting_cash: str = "1000",
) -> BacktestResult:
    """Consistent result without positions: the equity after each trading candle close and
    closed trades whose PnL sums to the final equity minus the starting cash."""
    base = run(flat(3 + len(equities)), starting_cash=D(starting_cash))
    if pnls is None:
        total = D(equities[-1]) - D(starting_cash)
        pnls = () if total == 0 else (str(total),)
    template = target_result().trades[0]
    realized = sum((D(pnl) for pnl in pnls), D(0))
    states = tuple(
        state.model_copy(update={"cash": D(equity), "equity": D(equity), "realized_pnl": realized})
        for state, equity in zip(base.candle_states, equities, strict=True)
    )
    return base.model_copy(
        update={
            "trades": tuple(template.model_copy(update={"realized_pnl": D(pnl)}) for pnl in pnls),
            "realized_pnl": realized,
            "final_cash": D(equities[-1]),
            "candle_states": states,
        }
    )


def by_reason(result: BacktestResult) -> dict[EntryRejectionReason, int]:
    report = build_performance_report(result)
    return {item.reason: item.count for item in report.trades.rejected_entries_by_reason}


def test_run_without_transactions_reports_zero_and_undefined_values() -> None:
    result = run(flat(6))

    report = build_performance_report(result)

    money = report.financials
    assert money.starting_cash == D("1000")
    assert money.final_cash == D("1000")
    assert money.final_equity == D("1000")
    assert money.realized_pnl == 0
    assert money.unrealized_pnl == 0
    assert money.total_pnl == 0
    assert money.total_return == 0
    assert money.total_fees_paid == 0
    assert money.open_position_valued is False
    assert money.open_position_quantity == 0
    assert money.open_position_net_value is None
    assert money.open_position_entry_cost is None
    stats = report.trades
    assert stats.fill_count == 0
    assert stats.closed_trade_count == 0
    assert stats.winning_trade_count == stats.losing_trade_count == 0
    assert stats.break_even_trade_count == 0
    assert stats.win_rate is None
    assert stats.gross_profit == stats.gross_loss == 0
    assert stats.profit_factor is None
    assert stats.average_trade_pnl is None
    assert stats.rejected_entry_count == 0
    assert all(item.count == 0 for item in stats.rejected_entries_by_reason)
    assert report.drawdown.max_drawdown_fraction == 0
    assert report.drawdown.max_drawdown_amount == 0
    assert report.drawdown.peak_time is None
    assert report.drawdown.trough_time is None


def test_report_carries_the_provenance_of_the_run() -> None:
    result = target_result()

    report = build_performance_report(result)

    assert report.config == result.config
    assert report.config.assumptions == result.config.assumptions
    assert report.strategy_id == "scripted_test"
    assert report.strategy_version == "0.1.0"
    assert report.strategy_config == result.strategy_config
    assert report.signal_config == result.signal_config
    assert report.indicator_settings == result.indicator_settings
    assert report.data_start == minute(0)
    assert report.warmup_candle_count == 3
    assert report.trading_candle_count == 4
    assert not hasattr(report, "fills")
    assert not hasattr(report, "candle_states")


def test_real_win_and_loss_with_exact_amounts() -> None:
    result = win_and_loss_result()
    assert [trade.realized_pnl for trade in result.trades] == [
        D("6.3733015"),
        D("-4.69262435"),
    ]

    report = build_performance_report(result)

    money = report.financials
    assert money.final_cash == D("1001.68067715")
    assert money.final_equity == D("1001.68067715")
    assert money.realized_pnl == D("1.68067715")
    assert money.unrealized_pnl == 0
    assert money.total_pnl == D("1.68067715")
    assert money.total_return == D("0.00168067715")
    # Two BUY fees of 0.30914785, the target SELL fee and the stop SELL fee.
    assert money.total_fees_paid == D("1.24390285")
    stats = report.trades
    assert stats.fill_count == 4
    assert stats.closed_trade_count == 2
    assert stats.winning_trade_count == 1
    assert stats.losing_trade_count == 1
    assert stats.break_even_trade_count == 0
    assert stats.win_rate == D("0.5")
    assert stats.gross_profit == D("6.3733015")
    assert stats.gross_loss == D("4.69262435")
    assert stats.profit_factor == RATIO.divide(D("6.3733015"), D("4.69262435"))
    assert stats.average_trade_pnl == D("0.840338575")
    # Peak after the target exit (minute 6, kept at the equal close of minute 7); trough
    # after the stop exit. The earlier drop of 1.12297085 from 1000 is relatively smaller.
    drawdown = report.drawdown
    assert drawdown.max_drawdown_amount == D("4.69262435")
    assert drawdown.max_drawdown_fraction == RATIO.divide(D("4.69262435"), D("1006.3733015"))
    assert drawdown.peak_equity == D("1006.3733015")
    assert drawdown.peak_time == minute(6)
    assert drawdown.trough_equity == D("1001.68067715")
    assert drawdown.trough_time == minute(9)


def test_only_winning_trade_has_no_profit_factor() -> None:
    report = build_performance_report(target_result())

    stats = report.trades
    assert stats.closed_trade_count == stats.winning_trade_count == 1
    assert stats.win_rate == 1
    assert stats.gross_loss == 0
    assert stats.profit_factor is None
    assert stats.average_trade_pnl == D("6.3733015")
    assert report.financials.total_return == D("0.0063733015")
    assert report.financials.total_fees_paid == D("0.6358185")
    # The held candle before the target exit closes at 998.87702915.
    assert report.drawdown.max_drawdown_amount == D("1.12297085")
    assert report.drawdown.max_drawdown_fraction == D("0.00112297085")
    assert report.drawdown.peak_time == minute(3)
    assert report.drawdown.trough_time == minute(5)


def test_open_end_position_is_valued_without_fictitious_sell() -> None:
    result = open_result()

    report = build_performance_report(result)

    assert result.trades == ()
    assert len(result.fills) == 1
    money = report.financials
    assert money.final_cash == D("876.03171215")
    assert money.final_equity == D("998.87702915")
    assert money.realized_pnl == 0
    # Net close-bid value 122.845317 minus the total entry cost 123.96828785.
    assert money.unrealized_pnl == D("-1.12297085")
    assert money.total_pnl == D("-1.12297085")
    assert money.total_return == D("-0.00112297085")
    assert money.open_position_valued is True
    assert money.open_position_quantity == D("1.234")
    assert money.open_position_net_value == D("122.845317")
    assert money.open_position_entry_cost == ENTRY_COST
    # Only the booked BUY fee; the hypothetical exit fee of the valuation is not paid.
    assert money.total_fees_paid == D("0.30914785")
    stats = report.trades
    assert stats.fill_count == 1
    assert stats.closed_trade_count == 0
    assert stats.win_rate is None
    assert stats.profit_factor is None
    assert stats.average_trade_pnl is None
    assert report.drawdown.max_drawdown_amount == D("1.12297085")
    assert report.drawdown.peak_time == minute(3)
    assert report.drawdown.trough_time == minute(5)


def test_win_loss_and_break_even_trades_together() -> None:
    result = synthetic(("1001", "1002"), pnls=("6", "-4", "0"))

    stats = build_performance_report(result).trades

    assert stats.closed_trade_count == 3
    assert stats.winning_trade_count == 1
    assert stats.losing_trade_count == 1
    assert stats.break_even_trade_count == 1
    # Break-even trades count in the denominator of the win rate.
    assert stats.win_rate == D("0." + "3" * 34)
    assert stats.gross_profit == D("6")
    assert stats.gross_loss == D("4")
    assert stats.profit_factor == D("1.5")
    assert stats.average_trade_pnl == D("0." + "6" * 33 + "7")


def test_only_losing_trades_have_profit_factor_zero() -> None:
    stats = build_performance_report(synthetic(("995",), pnls=("-2", "-3"))).trades

    assert stats.winning_trade_count == 0
    assert stats.losing_trade_count == 2
    assert stats.win_rate == 0
    assert stats.gross_profit == 0
    assert stats.gross_loss == D("5")
    assert stats.profit_factor == 0
    assert stats.average_trade_pnl == D("-2.5")


def test_rejected_entries_are_counted_per_reason_and_are_no_trades() -> None:
    # Cash 100 cannot pay entry cost 123.97: entries at 4 and 6 fail; the signal at 7 has
    # no next open in the window.
    result = run(flat(8), long_at=(3, 5, 7), starting_cash=D("100"))

    report = build_performance_report(result)

    counts = by_reason(result)
    assert list(counts) == list(EntryRejectionReason)
    assert counts[EntryRejectionReason.INSUFFICIENT_CASH] == 2
    assert counts[EntryRejectionReason.NO_NEXT_OPEN_IN_WINDOW] == 1
    assert sum(counts.values()) == report.trades.rejected_entry_count == 3
    assert report.trades.closed_trade_count == 0
    assert report.trades.losing_trade_count == 0
    assert report.financials.total_pnl == 0
    assert report.drawdown.max_drawdown_amount == 0


def test_example_series_return_and_drawdown() -> None:
    report = build_performance_report(synthetic(("120", "90", "110"), starting_cash="100"))

    assert report.financials.total_pnl == D("10")
    assert report.financials.total_return == D("0.10")
    assert report.drawdown.max_drawdown_fraction == D("0.25")
    assert report.drawdown.max_drawdown_amount == D("30")
    assert report.drawdown.peak_time == minute(4)
    assert report.drawdown.trough_time == minute(5)
    assert report.drawdown.peak_equity == D("120")
    assert report.drawdown.trough_equity == D("90")


@pytest.mark.parametrize(
    ("equities", "fraction", "amount", "peak", "trough"),
    [
        (("90", "95"), "0.1", "10", 3, 4),
        (("110", "99", "120", "96"), "0.2", "24", 6, 7),
        (("50", "1000", "600"), "0.5", "50", 3, 4),
        (("120", "110", "120", "108"), "0.1", "12", 4, 7),
        (("90", "200", "180"), "0.1", "10", 3, 4),
        (("100", "100", "110", "120"), "0", "0", None, None),
    ],
    ids=[
        "from_starting_cash",
        "new_peak",
        "amount_belongs_to_largest_fraction",
        "equal_peak_keeps_first_peak_time",
        "equal_maximum_keeps_first_trough",
        "no_drawdown",
    ],
)
def test_drawdown_on_candle_closes(
    equities: tuple[str, ...],
    fraction: str,
    amount: str,
    peak: int | None,
    trough: int | None,
) -> None:
    drawdown = build_performance_report(synthetic(equities, starting_cash="100")).drawdown

    assert drawdown.max_drawdown_fraction == D(fraction)
    assert drawdown.max_drawdown_amount == D(amount)
    assert drawdown.peak_time == (None if peak is None else minute(peak))
    assert drawdown.trough_time == (None if trough is None else minute(trough))


def test_ratios_are_independent_of_the_global_decimal_context() -> None:
    result = synthetic(("1200", "1100", "1007"), pnls=("10", "-3", "0"))
    expected = build_performance_report(result)

    with localcontext(Context(prec=3, rounding=ROUND_DOWN)):
        report = build_performance_report(result)

    assert report == expected
    stats = report.trades
    assert stats.profit_factor == D("3." + "3" * 33)
    assert stats.win_rate == D("0." + "3" * 34)
    assert stats.average_trade_pnl == D("2." + "3" * 33)
    assert report.financials.total_return == D("0.007")
    # 193 / 1200 at 34 significant digits, half-even.
    assert report.drawdown.max_drawdown_fraction == D("0.1608" + "3" * 30)
    assert report.drawdown.max_drawdown_amount == D("193")


def test_real_chain_report_with_decimal_strings_in_json() -> None:
    candles = zigzag(80)
    config = make_config(candles, start=40, starting_cash=D("10000"), desired_quantity=D("1"))
    result = run_backtest(config, candles)

    report = build_performance_report(result)

    money = report.financials
    assert isinstance(report.strategy_config, EmaTrendRsiConfig)
    assert report.trades.closed_trade_count == len(result.trades)
    assert report.trades.fill_count == len(result.fills) > 0
    assert money.total_pnl == money.realized_pnl + money.unrealized_pnl
    assert money.total_fees_paid == sum((fill.fee for fill in result.fills), D(0))
    assert money.open_position_valued is (result.open_position is not None)

    data: dict[str, Any] = json.loads(report.model_dump_json())
    assert data["strategy_id"] == "ema_trend_rsi"
    assert data["strategy_config"] == {
        "rsi_min": "50",
        "rsi_max": "70",
        "exit_rsi": "75",
        "min_relative_volume": "1.0",
    }
    assert data["config"]["starting_cash"] == "10000"
    assert data["config"]["assumptions"]["taker_fee_rate"] == "0.0025"
    for name in (
        "starting_cash",
        "final_cash",
        "final_equity",
        "realized_pnl",
        "unrealized_pnl",
        "total_pnl",
        "total_return",
        "total_fees_paid",
    ):
        assert data["financials"][name] == str(getattr(money, name))
    assert data["trades"]["gross_profit"] == str(report.trades.gross_profit)
    assert data["drawdown"]["max_drawdown_fraction"] == str(report.drawdown.max_drawdown_fraction)
    assert data["drawdown"]["max_drawdown_amount"] == str(report.drawdown.max_drawdown_amount)


def _replace_state(result: BacktestResult, index: int, **changes: Any) -> BacktestResult:
    states = list(result.candle_states)
    states[index] = states[index].model_copy(update=changes)
    return result.model_copy(update={"candle_states": tuple(states)})


def _wrong_trade_pnl() -> BacktestResult:
    result = target_result()
    trade = result.trades[0].model_copy(update={"realized_pnl": D("6")})
    return result.model_copy(update={"trades": (trade,)})


def _changed_open_position(**changes: Any) -> BacktestResult:
    result = open_result()
    position = result.open_position
    assert position is not None
    return result.model_copy(update={"open_position": position.model_copy(update=changes)})


def _truncated() -> BacktestResult:
    result = target_result()
    return result.model_copy(
        update={"candle_states": result.candle_states[:-1], "trading_candle_count": 3}
    )


INCONSISTENT: dict[str, Callable[[], BacktestResult]] = {
    "no_states": lambda: target_result().model_copy(
        update={"candle_states": (), "trading_candle_count": 1}
    ),
    "state_count": lambda: target_result().model_copy(update={"trading_candle_count": 5}),
    "gap": lambda: _replace_state(target_result(), 1, open_time=minute(5), close_time=minute(6)),
    "window_start": lambda: target_result().model_copy(
        update={"config": target_result().config.model_copy(update={"start": minute(2)})}
    ),
    "window_end": _truncated,
    "interval_length": lambda: _replace_state(target_result(), 3, close_time=minute(8)),
    "final_cash": lambda: target_result().model_copy(update={"final_cash": D("1006")}),
    "realized_pnl": lambda: target_result().model_copy(update={"realized_pnl": D(0)}),
    "trade_sum": _wrong_trade_pnl,
    "equity": lambda: _replace_state(target_result(), 3, equity=D("1007")),
    "position_without_value": lambda: _replace_state(open_result(), 3, position_net_value=None),
    "missing_open_position": lambda: open_result().model_copy(update={"open_position": None}),
    "quantity": lambda: _changed_open_position(quantity=D("1.233")),
    "position_not_held": lambda: target_result().model_copy(
        update={"open_position": open_result().open_position}
    ),
    "total_pnl": lambda: _changed_open_position(total_entry_cost=D("123")),
    "unrepresentable": lambda: synthetic(("1E+600",), pnls=("1E+600",)),
}


@pytest.mark.parametrize("name", list(INCONSISTENT))
def test_inconsistent_result_is_rejected_without_partial_report(name: str) -> None:
    result = INCONSISTENT[name]()

    with pytest.raises(BacktestReportError):
        build_performance_report(result)


def test_report_does_not_change_the_result() -> None:
    result = win_and_loss_result()
    before = result.model_dump()

    build_performance_report(result)

    assert result.model_dump() == before
