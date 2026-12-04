"""Pure validation and accounting for a full paper-position exit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException, localcontext
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from pydantic import Field

from app.domain.market import (
    FeeRateOrigin,
    FeeRates,
    Instrument,
    InvalidTradingValueError,
    MarketStatus,
    MarketType,
    RoundingDirection,
    TradingRules,
    round_price,
    round_quantity_down,
)
from app.domain.market.values import DomainModel, PositiveDecimal, UtcDatetime
from app.paper_trading.calculations import exact_context, exit_amounts

if TYPE_CHECKING:
    from app.paper_trading.ledger import PaperPosition


class PaperPositionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class PaperClosePolicy(DomainModel):
    max_price_age_seconds: Annotated[int, Field(gt=0)]
    max_rules_age_seconds: Annotated[int, Field(gt=0)]
    max_fee_age_seconds: Annotated[int, Field(gt=0)]
    slippage_fraction: Annotated[Decimal, Field(ge=0, lt=1, allow_inf_nan=False)]


class PaperCloseRequest(DomainModel):
    close_id: UUID
    evaluated_at: UtcDatetime
    reference_price: PositiveDecimal
    price_observed_at: UtcDatetime
    instrument: Instrument
    trading_rules: TradingRules
    fee_rates: FeeRates
    policy: PaperClosePolicy


@dataclass(frozen=True, slots=True)
class PaperCloseOutcome:
    position: PaperPosition | None
    reasons: tuple[str, ...]


def _age_reason(
    observed_at: datetime, evaluated_at: datetime, maximum_seconds: int, name: str
) -> str | None:
    delta = evaluated_at - observed_at
    age_microseconds = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if age_microseconds < 0:
        return f"timestamp_future:{name}"
    if age_microseconds > maximum_seconds * 1_000_000:
        return f"data_stale:{name}"
    return None


def _validate_contract(position: PaperPosition, request: PaperCloseRequest) -> None:
    if (
        request.instrument.id != position.instrument_id
        or request.instrument.quote_asset != position.quote_asset
        or request.instrument.market_type is not MarketType.CRYPTO_SPOT
        or request.trading_rules.instrument_id != position.instrument_id
        or request.trading_rules.source != position.source
        or request.fee_rates.source != position.source
    ):
        raise ValueError("close request does not match the stored position contract")


def validate_close_request(
    position: PaperPosition, request: PaperCloseRequest, last_activity_at: datetime
) -> None:
    """Validate contract and account chronology before any close valuation or mutation."""
    _validate_contract(position, request)
    if request.evaluated_at < last_activity_at:
        raise ValueError("close time must not precede the last account activity")
    if position.status is PaperPositionStatus.CLOSED:
        raise ValueError("position is already closed")


def close_position(
    position: PaperPosition,
    request: PaperCloseRequest,
    last_observed: datetime | None,
    last_activity_at: datetime,
) -> PaperCloseOutcome:
    """Validate a full close and return a closed copy, or ordered business reasons."""
    from app.paper_trading.ledger import PaperPosition

    validate_close_request(position, request, last_activity_at)

    rules = request.trading_rules
    fees = request.fee_rates
    reasons: list[str] = []
    if not request.instrument.is_active:
        reasons.append("instrument_inactive")
    if rules.market_status is not MarketStatus.OPEN:
        reasons.append("market_not_open")
    for name in (
        "price_step",
        "quantity_step",
        "minimum_base_quantity",
        "minimum_quote_notional",
    ):
        if getattr(rules, name) is None:
            reasons.append(f"rule_missing:{name}")
    if fees.taker_fee_rate is None:
        reasons.append("taker_fee_missing")
    if fees.origin is not FeeRateOrigin.ACCOUNT:
        reasons.append("fee_origin_not_account")
    for observed_at, maximum, name in (
        (request.price_observed_at, request.policy.max_price_age_seconds, "price"),
        (rules.observed_at, request.policy.max_rules_age_seconds, "rules"),
        (fees.observed_at, request.policy.max_fee_age_seconds, "fees"),
    ):
        reason = _age_reason(observed_at, request.evaluated_at, maximum, name)
        if reason is not None:
            reasons.append(reason)
    if request.price_observed_at < position.filled_at:
        reasons.append("price_before_entry")
    if last_observed is not None and request.price_observed_at <= last_observed:
        reasons.append("price_not_newer")
    if reasons:
        return PaperCloseOutcome(position=None, reasons=tuple(reasons))

    assert rules.quantity_step is not None
    assert rules.price_step is not None
    assert rules.minimum_base_quantity is not None
    assert rules.minimum_quote_notional is not None
    assert fees.taker_fee_rate is not None
    try:
        if round_quantity_down(position.quantity, rules) != position.quantity:
            return PaperCloseOutcome(position=None, reasons=("quantity_not_on_step",))
        rounded_price = round_price(request.reference_price, rules, RoundingDirection.DOWN)
        with localcontext(exact_context()):
            exit_price = rounded_price * (1 - request.policy.slippage_fraction)
        if position.quantity < rules.minimum_base_quantity:
            return PaperCloseOutcome(position=None, reasons=("minimum_base_quantity",))
        with localcontext(exact_context()):
            exit_notional = position.quantity * exit_price
        if exit_notional < rules.minimum_quote_notional:
            return PaperCloseOutcome(position=None, reasons=("minimum_quote_notional",))
        notional, fee, proceeds, pnl = exit_amounts(
            position.quantity, exit_price, fees.taker_fee_rate, position.total_cost
        )
    except InvalidTradingValueError:
        return PaperCloseOutcome(position=None, reasons=("step_rounding_not_supported",))
    except DecimalException:
        return PaperCloseOutcome(position=None, reasons=("arithmetic_not_supported",))

    return PaperCloseOutcome(
        position=PaperPosition(
            **{
                **position.model_dump(),
                "status": PaperPositionStatus.CLOSED,
                "close_id": request.close_id,
                "closed_at": request.evaluated_at,
                "price_observed_at": request.price_observed_at,
                "exit_price": exit_price,
                "exit_fee_rate": fees.taker_fee_rate,
                "exit_notional": notional,
                "exit_fee": fee,
                "net_proceeds": proceeds,
                "realized_pnl": pnl,
                "close_request": request,
            }
        ),
        reasons=(),
    )
