"""Provider-neutral, read-only view of an exchange order. No submit, amend or cancel."""

from enum import StrEnum
from typing import Literal, Protocol, Self
from uuid import UUID

from pydantic import model_validator

from app.domain.market.values import AssetCode, DomainModel, ExternalId
from app.live_trading.models import (
    ExchangeStatus,
    FillSource,
    LiveFill,
    Market,
    NonNegativeAmount,
    PositiveAmount,
    Reason,
)

ExchangeOrderType = Literal[
    "limit", "market", "stop_loss", "stop_loss_limit", "take_profit", "take_profit_limit"
]
ExchangeTimeInForce = Literal["GTC", "IOC", "FOK", "GTD"]


class ReadOutcome(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    INVALID_PAYLOAD = "invalid_payload"


class PayloadDefect(StrEnum):
    """Where an invalid payload failed. Only ``identity`` leaves the order unverified."""

    IDENTITY = "identity"
    ORDER = "order"
    FILL = "fill"


class ExchangeOrderView(DomainModel):
    market: Market
    exchange_order_id: ExternalId
    client_order_id: UUID
    side: Literal["buy", "sell"]
    order_type: ExchangeOrderType
    time_in_force: ExchangeTimeInForce | None = None
    status: ExchangeStatus
    amount: PositiveAmount
    filled_amount: NonNegativeAmount
    amount_remaining: NonNegativeAmount
    fee_paid: NonNegativeAmount | None = None
    fee_currency: AssetCode | None = None
    restatement_reason: Reason | None = None
    fills: tuple[LiveFill, ...] = ()

    @model_validator(mode="after")
    def validate_fills(self) -> Self:
        if any(
            fill.source != FillSource.REST_ORDER
            or fill.market != self.market
            or fill.exchange_order_id != self.exchange_order_id
            for fill in self.fills
        ):
            raise ValueError("order fills must be REST order fills of this order")
        if len({fill.fill_id for fill in self.fills}) != len(self.fills):
            raise ValueError("order fills must have unique IDs")
        return self


class ExchangeOrderRead(DomainModel):
    outcome: ReadOutcome
    order: ExchangeOrderView | None = None
    defect: PayloadDefect | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if (self.order is not None) != (self.outcome == ReadOutcome.FOUND):
            raise ValueError("an order view is present exactly when the order was found")
        if (self.defect is not None) != (self.outcome == ReadOutcome.INVALID_PAYLOAD):
            raise ValueError("a defect is present exactly for an invalid payload")
        return self

    @property
    def identity_verified(self) -> bool:
        """The response matched the requested market and order identity."""
        return self.outcome == ReadOutcome.FOUND or self.defect in {
            PayloadDefect.ORDER,
            PayloadDefect.FILL,
        }


class ExchangeOrderReader(Protocol):
    async def get_order(
        self,
        market: str,
        *,
        exchange_order_id: str | None = None,
        client_order_id: UUID | None = None,
    ) -> ExchangeOrderRead:
        """Read one own order by exactly one of the exchange or client order ID."""
        ...
