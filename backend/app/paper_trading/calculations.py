"""Exact entry accounting shared by simulation and fill validation."""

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


def entry_amounts(
    quantity: Decimal, price: Decimal, fee_rate: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    """Return notional, quote-denominated fee and total cost, or raise."""
    context = Context(
        prec=512,
        rounding=ROUND_HALF_EVEN,
        Emax=999999,
        Emin=-999999,
        traps=[Inexact, InvalidOperation, DivisionByZero, Overflow, Underflow],
    )
    with localcontext(context):
        notional = quantity * price
        fee = notional * fee_rate
        return notional, fee, notional + fee
