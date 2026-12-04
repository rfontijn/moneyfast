"""Exact paper accounting shared by simulation, fill validation and valuation."""

from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Underflow,
    localcontext,
)


def exact_context() -> Context:
    """Local context that raises instead of rounding; independent of the global context."""
    return Context(
        prec=512,
        rounding=ROUND_HALF_EVEN,
        Emax=999999,
        Emin=-999999,
        traps=[Inexact, InvalidOperation, DivisionByZero, Overflow, Underflow],
    )


def entry_amounts(
    quantity: Decimal, price: Decimal, fee_rate: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    """Return notional, quote-denominated fee and total cost, or raise."""
    with localcontext(exact_context()):
        notional = quantity * price
        fee = notional * fee_rate
        return notional, fee, notional + fee


def stop_value(quantity: Decimal, stop_fill: Decimal, fee_rate: Decimal) -> Decimal:
    """Net quote proceeds of a sale at the estimated stop fill after taker fee, or raise."""
    with localcontext(exact_context()):
        return quantity * stop_fill * (1 - fee_rate)


def exit_amounts(
    quantity: Decimal, exit_price: Decimal, fee_rate: Decimal, total_cost: Decimal
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return exit notional, fee, net proceeds and realized PnL, or raise."""
    with localcontext(exact_context()):
        notional = quantity * exit_price
        fee = notional * fee_rate
        proceeds = notional - fee
        return notional, fee, proceeds, proceeds - total_cost
