from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal, Inexact, localcontext
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.market import (
    FeeRateOrigin,
    FeeRates,
    InstrumentId,
    InvalidTradingValueError,
    MarketStatus,
    MissingTradingRuleError,
    RoundingDirection,
    TradingRules,
    meets_minimum_base_quantity,
    meets_minimum_quote_notional,
    round_price,
    round_quantity_down,
    round_to_step,
)
from app.domain.market.step_rounding import MAX_COEFFICIENT_DIGITS, MAX_EXPONENT_SPREAD

INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
OBSERVED_AT = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CET = timezone(timedelta(hours=1))
DOWN = RoundingDirection.DOWN
UP = RoundingDirection.UP


def make_rules(**overrides: Any) -> TradingRules:
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "source": "test",
        "observed_at": OBSERVED_AT,
        "market_status": MarketStatus.OPEN,
        "price_step": Decimal("0.05"),
        "quantity_step": Decimal("0.001"),
        "minimum_base_quantity": Decimal("0.123"),
        "minimum_quote_notional": Decimal("5"),
    }
    values.update(overrides)
    return TradingRules(**values)


def make_fees(**overrides: Any) -> FeeRates:
    values: dict[str, Any] = {
        "source": "test",
        "observed_at": OBSERVED_AT,
        "origin": FeeRateOrigin.ESTIMATE,
        "maker_fee_rate": Decimal("0.0015"),
        "taker_fee_rate": Decimal("0.0025"),
    }
    values.update(overrides)
    return FeeRates(**values)


# --- Trading rules model ---------------------------------------------------------


def test_rules_keep_known_values_and_normalize_to_utc() -> None:
    rules = make_rules(observed_at=datetime(2026, 1, 5, 11, 0, tzinfo=CET))

    assert rules.observed_at == OBSERVED_AT
    assert rules.observed_at.tzinfo == UTC
    assert rules.price_step == Decimal("0.05")
    assert rules.market_status is MarketStatus.OPEN


def test_unknown_rules_stay_explicitly_unknown() -> None:
    rules = make_rules(
        market_status=MarketStatus.UNKNOWN,
        price_step=None,
        quantity_step=None,
        minimum_base_quantity=None,
        minimum_quote_notional=None,
    )

    assert rules.price_step is None
    assert rules.quantity_step is None
    assert rules.minimum_base_quantity is None
    assert rules.minimum_quote_notional is None


@pytest.mark.parametrize(
    "field",
    ["price_step", "quantity_step", "minimum_base_quantity", "minimum_quote_notional"],
)
def test_rules_must_be_passed_explicitly(field: str) -> None:
    values = make_rules().model_dump()
    del values[field]

    with pytest.raises(ValidationError):
        TradingRules(**values)


@pytest.mark.parametrize(
    "field",
    ["price_step", "quantity_step", "minimum_base_quantity", "minimum_quote_notional"],
)
@pytest.mark.parametrize(
    "value",
    [Decimal("0"), Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity"), 0.05, 1, "0.05"],
)
def test_rules_reject_invalid_values(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_rules(**{field: value})


def test_rules_reject_naive_observed_at() -> None:
    with pytest.raises(ValidationError):
        make_rules(observed_at=datetime(2026, 1, 5, 10, 0))


def test_rules_reject_plain_string_market_status() -> None:
    with pytest.raises(ValidationError):
        make_rules(market_status="open")


# --- Fee rates model -------------------------------------------------------------


def test_fee_rates_are_fractions() -> None:
    fees = make_fees()

    assert fees.taker_fee_rate == Decimal("0.0025")
    assert fees.taker_fee_rate is not None
    assert Decimal("1000") * fees.taker_fee_rate == Decimal("2.5")


def test_known_zero_fee_differs_from_unknown_fee() -> None:
    fees = make_fees(origin=FeeRateOrigin.PUBLISHED_SCHEDULE, maker_fee_rate=Decimal("0"))
    unknown = make_fees(maker_fee_rate=None, taker_fee_rate=None)

    assert fees.maker_fee_rate == Decimal("0")
    assert fees.maker_fee_rate is not None
    assert unknown.maker_fee_rate is None
    assert unknown.taker_fee_rate is None


def test_fee_rate_of_one_is_accepted() -> None:
    assert make_fees(taker_fee_rate=Decimal("1")).taker_fee_rate == Decimal("1")


@pytest.mark.parametrize("field", ["maker_fee_rate", "taker_fee_rate"])
@pytest.mark.parametrize(
    "value",
    [Decimal("-0.0001"), Decimal("1.0001"), Decimal("NaN"), Decimal("Infinity"), 0.0025, 0],
)
def test_fee_rates_reject_invalid_values(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_fees(**{field: value})


def test_fee_rates_reject_naive_observed_at() -> None:
    with pytest.raises(ValidationError):
        make_fees(observed_at=datetime(2026, 1, 5, 10, 0))


# --- Step rounding ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "step", "direction", "expected"),
    [
        ("1.03", "0.05", DOWN, "1.00"),
        ("1.03", "0.05", UP, "1.05"),
        ("1.05", "0.05", DOWN, "1.05"),
        ("1.05", "0.05", UP, "1.05"),
        ("1.0037", "0.0025", DOWN, "1.0025"),
        ("1.0037", "0.0025", UP, "1.0050"),
        ("1", "0.3", DOWN, "0.9"),
        ("1", "0.3", UP, "1.2"),
        ("123.4", "5", DOWN, "120"),
        ("123.4", "5", UP, "125"),
    ],
)
def test_round_to_step(value: str, step: str, direction: RoundingDirection, expected: str) -> None:
    result = round_to_step(Decimal(value), Decimal(step), direction)

    assert result == Decimal(expected)
    assert result.is_finite()


def test_round_to_step_result_is_a_multiple_of_the_step() -> None:
    step = Decimal("0.05")

    assert round_to_step(Decimal("1.03"), step, DOWN) % step == 0
    assert round_to_step(Decimal("1.03"), step, UP) % step == 0


def test_round_price_uses_the_rules_step_and_explicit_direction() -> None:
    rules = make_rules()

    assert round_price(Decimal("1.03"), rules, DOWN) == Decimal("1.00")
    assert round_price(Decimal("1.03"), rules, UP) == Decimal("1.05")


def test_round_price_requires_a_direction() -> None:
    with pytest.raises(InvalidTradingValueError):
        round_price(Decimal("1.03"), make_rules(), "up")  # type: ignore[arg-type]


def test_price_rounding_down_to_zero_is_invalid() -> None:
    with pytest.raises(InvalidTradingValueError):
        round_price(Decimal("0.04"), make_rules(), DOWN)


def test_quantity_rounds_down_to_the_step() -> None:
    assert round_quantity_down(Decimal("0.12345"), make_rules()) == Decimal("0.123")


def test_quantity_rounding_to_zero_is_invalid() -> None:
    with pytest.raises(InvalidTradingValueError):
        round_quantity_down(Decimal("0.0004"), make_rules())


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [("0.124", True), ("0.123", True), ("0.1229", False)],
)
def test_minimum_base_quantity_is_checked_separately(quantity: str, expected: bool) -> None:
    assert meets_minimum_base_quantity(Decimal(quantity), make_rules()) is expected


@pytest.mark.parametrize(
    ("price", "quantity", "expected"),
    [("10.00", "0.6", True), ("10.00", "0.5", True), ("10.00", "0.4999", False)],
)
def test_minimum_quote_notional(price: str, quantity: str, expected: bool) -> None:
    result = meets_minimum_quote_notional(Decimal(price), Decimal(quantity), make_rules())

    assert result is expected


def test_missing_rules_raise_instead_of_falling_back() -> None:
    rules = make_rules(
        price_step=None,
        quantity_step=None,
        minimum_base_quantity=None,
        minimum_quote_notional=None,
    )

    with pytest.raises(MissingTradingRuleError, match="price_step"):
        round_price(Decimal("1.03"), rules, DOWN)
    with pytest.raises(MissingTradingRuleError, match="quantity_step"):
        round_quantity_down(Decimal("1"), rules)
    with pytest.raises(MissingTradingRuleError, match="minimum_base_quantity"):
        meets_minimum_base_quantity(Decimal("1"), rules)
    with pytest.raises(MissingTradingRuleError, match="minimum_quote_notional"):
        meets_minimum_quote_notional(Decimal("1"), Decimal("1"), rules)


@pytest.mark.parametrize(
    "value",
    [Decimal("0"), Decimal("-1.03"), Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), 1.03],
)
def test_round_to_step_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(InvalidTradingValueError):
        round_to_step(value, Decimal("0.05"), DOWN)


@pytest.mark.parametrize(
    "step",
    [Decimal("0"), Decimal("-0.05"), Decimal("NaN"), Decimal("Infinity"), 0.05],
)
def test_round_to_step_rejects_invalid_steps(step: Any) -> None:
    with pytest.raises(InvalidTradingValueError):
        round_to_step(Decimal("1.03"), step, DOWN)


def test_round_to_step_accepts_the_maximum_exponent_spread() -> None:
    assert MAX_EXPONENT_SPREAD == 64
    assert round_to_step(Decimal("1E64"), Decimal("1"), DOWN) == Decimal("1E64")
    assert round_to_step(Decimal("1"), Decimal("1E-64"), UP) == Decimal("1")


@pytest.mark.parametrize(
    ("value", "step"),
    [(Decimal("1E65"), Decimal("1")), (Decimal("1"), Decimal("1E-65"))],
)
def test_round_to_step_rejects_a_larger_exponent_spread(value: Decimal, step: Decimal) -> None:
    with pytest.raises(InvalidTradingValueError, match="differ too much in scale"):
        round_to_step(value, step, DOWN)


def test_round_to_step_accepts_the_maximum_coefficient_length() -> None:
    value = Decimal("1" * MAX_COEFFICIENT_DIGITS)

    assert round_to_step(value, Decimal("1"), DOWN) == value


@pytest.mark.parametrize("position", ["value", "step"])
def test_round_to_step_rejects_too_many_digits(position: str) -> None:
    # Far beyond Python's int/str conversion limit; must not surface as a plain ValueError.
    huge = Decimal("1" * 5000)
    value, step = (huge, Decimal("1")) if position == "value" else (Decimal("1"), huge)

    with pytest.raises(InvalidTradingValueError, match="too many digits"):
        round_to_step(value, step, DOWN)


@pytest.mark.parametrize("quantity", [Decimal("0"), Decimal("-0.5"), Decimal("NaN"), 0.5])
def test_minimum_checks_reject_invalid_quantities(quantity: Any) -> None:
    rules = make_rules()

    with pytest.raises(InvalidTradingValueError):
        meets_minimum_base_quantity(quantity, rules)
    with pytest.raises(InvalidTradingValueError):
        meets_minimum_quote_notional(Decimal("10"), quantity, rules)


def test_rounding_is_independent_of_the_global_decimal_context() -> None:
    long_value = Decimal("123.456789012345678901234567")
    fine_step = Decimal("0.000000000000000001")
    expected = (
        round_to_step(Decimal("1.03"), Decimal("0.05"), DOWN),
        round_to_step(Decimal("1.0037"), Decimal("0.0025"), UP),
        round_to_step(long_value, fine_step, DOWN),
        round_to_step(long_value, fine_step, UP),
        meets_minimum_quote_notional(Decimal("10.00"), Decimal("0.4999"), make_rules()),
    )

    with localcontext() as context:
        context.prec = 2
        context.rounding = ROUND_UP
        context.traps[Inexact] = True
        changed = (
            round_to_step(Decimal("1.03"), Decimal("0.05"), DOWN),
            round_to_step(Decimal("1.0037"), Decimal("0.0025"), UP),
            round_to_step(long_value, fine_step, DOWN),
            round_to_step(long_value, fine_step, UP),
            meets_minimum_quote_notional(Decimal("10.00"), Decimal("0.4999"), make_rules()),
        )

    assert changed == expected
    assert expected[2] == Decimal("123.456789012345678901")
    assert expected[3] == Decimal("123.456789012345678902")
