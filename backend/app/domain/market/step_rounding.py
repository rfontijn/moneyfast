"""Exact rounding helpers for fixed price and quantity steps.

The helpers are pure and independent of the global ``decimal`` context: stepping uses
integer arithmetic on the Decimal coefficients, and the notional uses an explicit
local context that traps inexact results. Missing rules and invalid input raise; there
is never a fallback. The helpers do not approve orders and do not change signals.
"""

from decimal import MAX_EMAX, MIN_EMIN, ROUND_HALF_EVEN, Context, Decimal, Inexact
from enum import StrEnum

from app.domain.market.trading_rules import TradingRules

MAX_EXPONENT_SPREAD = 64
"""Largest supported difference between the exponents of a value and its step."""

MAX_COEFFICIENT_DIGITS = 1000
"""Largest supported coefficient length of a value or step.

Keeps every int/str conversion well below Python's integer string conversion limit.
"""


class TradingRuleError(ValueError):
    """Base error for trading-rule helpers."""


class MissingTradingRuleError(TradingRuleError):
    """A rule needed for the calculation is unknown."""


class InvalidTradingValueError(TradingRuleError):
    """A value or step is not a positive, finite Decimal, or the result is not valid."""


class RoundingDirection(StrEnum):
    """Explicit direction when snapping a price to its step."""

    UP = "up"
    DOWN = "down"


def round_to_step(value: Decimal, step: Decimal, direction: RoundingDirection) -> Decimal:
    """Snap ``value`` to a whole multiple of ``step`` in the given direction.

    Supports any positive step, for example ``0.05``. A result of zero is invalid.
    """
    value = _require_positive(value, "value")
    step = _require_positive(step, "step")
    if not isinstance(direction, RoundingDirection):
        raise InvalidTradingValueError("direction must be a RoundingDirection")
    for name, number in (("value", value), ("step", step)):
        if len(number.as_tuple().digits) > MAX_COEFFICIENT_DIGITS:
            raise InvalidTradingValueError(f"{name} has too many digits")
    value_exponent = _exponent(value)
    step_exponent = _exponent(step)
    exponent = min(value_exponent, step_exponent)
    if max(value_exponent, step_exponent) - exponent > MAX_EXPONENT_SPREAD:
        raise InvalidTradingValueError("value and step differ too much in scale")
    scaled_value = _scaled_coefficient(value, exponent)
    scaled_step = _scaled_coefficient(step, exponent)
    if direction is RoundingDirection.DOWN:
        multiples = scaled_value // scaled_step
    else:
        multiples = -(-scaled_value // scaled_step)
    if multiples == 0:
        raise InvalidTradingValueError("value rounds to zero")
    # The string constructor is exact and ignores the context precision.
    return Decimal(f"{multiples * scaled_step}E{exponent}")


def round_price(price: Decimal, rules: TradingRules, direction: RoundingDirection) -> Decimal:
    """Snap a price to the known price step; the direction is always explicit."""
    step = _known(rules.price_step, "price_step", rules)
    return round_to_step(price, step, direction)


def round_quantity_down(quantity: Decimal, rules: TradingRules) -> Decimal:
    """Round a quantity down to the known quantity step."""
    step = _known(rules.quantity_step, "quantity_step", rules)
    return round_to_step(quantity, step, RoundingDirection.DOWN)


def meets_minimum_base_quantity(quantity: Decimal, rules: TradingRules) -> bool:
    """Whether a quantity is at least the known minimum base quantity."""
    minimum = _known(rules.minimum_base_quantity, "minimum_base_quantity", rules)
    return _require_positive(quantity, "quantity") >= minimum


def meets_minimum_quote_notional(price: Decimal, quantity: Decimal, rules: TradingRules) -> bool:
    """Whether ``price × quantity`` is at least the known minimum quote notional."""
    minimum = _known(rules.minimum_quote_notional, "minimum_quote_notional", rules)
    price = _require_positive(price, "price")
    quantity = _require_positive(quantity, "quantity")
    context = Context(
        prec=len(price.as_tuple().digits) + len(quantity.as_tuple().digits),
        rounding=ROUND_HALF_EVEN,
        Emax=MAX_EMAX,
        Emin=MIN_EMIN,
        traps=[Inexact],
    )
    return context.multiply(price, quantity) >= minimum


def _known(value: Decimal | None, name: str, rules: TradingRules) -> Decimal:
    if value is None:
        raise MissingTradingRuleError(
            f"{name} is unknown for instrument {rules.instrument_id} on {rules.source}"
        )
    return value


def _require_positive(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise InvalidTradingValueError(f"{name} must be a Decimal")
    if not value.is_finite():
        raise InvalidTradingValueError(f"{name} must be finite")
    if value <= 0:
        raise InvalidTradingValueError(f"{name} must be positive")
    return value


def _exponent(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        raise InvalidTradingValueError("value must be finite")
    return exponent


def _scaled_coefficient(value: Decimal, exponent: int) -> int:
    """The integer ``n`` with ``value == n × 10**exponent``; ``exponent`` ≤ value's."""
    sign, digits, value_exponent = value.as_tuple()
    assert isinstance(value_exponent, int)
    coefficient = int("".join(str(digit) for digit in digits))
    scaled: int = coefficient * 10 ** (value_exponent - exponent)
    return -scaled if sign else scaled
