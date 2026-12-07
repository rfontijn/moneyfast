"""Provider-neutral exchange contracts for live orders.

The readers are read-only. The single writer may place exactly two order shapes: a FOK limit
buy and one stop-loss sell (TASK-025D0). There is no amend, cancel, market order or generic
request, and nothing here retries.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.market.values import AssetCode, DomainModel, ExternalId
from app.live_trading.limits import (
    DEFINITIVE_REJECTION_CODES,
    DEFINITIVE_REJECTION_HTTP_STATUS,
)
from app.live_trading.models import (
    ExchangeStatus,
    FillSource,
    LiveFill,
    LiveOperatorId,
    Market,
    NonNegativeAmount,
    PositiveAmount,
    Reason,
    TriggerReference,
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


# Bitvavo documents ``operatorId`` as a signed 64-bit integer.
OperatorId = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]


def _validate_page(outcome: ReadOutcome, defect: PayloadDefect | None, items: int) -> None:
    if outcome == ReadOutcome.NOT_FOUND:
        raise ValueError("a list read has no not_found outcome")
    if items and outcome != ReadOutcome.FOUND:
        raise ValueError("items are present only for a successful page read")
    if (defect is not None) != (outcome == ReadOutcome.INVALID_PAYLOAD):
        raise ValueError("a defect is present exactly for an invalid payload")


class ExchangeOrderPage(DomainModel):
    """One page of a market's order list. ``found`` means the page itself was read."""

    outcome: ReadOutcome
    # Orders carrying a client order ID, fully mapped like a single Get order.
    orders: tuple[ExchangeOrderView, ...] = ()
    # Orders without a client order ID. ScalpAI always sets one, so these are external.
    external_order_ids: tuple[ExternalId, ...] = ()
    defect: PayloadDefect | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        _validate_page(self.outcome, self.defect, len(self.orders) + len(self.external_order_ids))
        ids = [order.exchange_order_id for order in self.orders] + list(self.external_order_ids)
        if len(set(ids)) != len(ids):
            raise ValueError("an order page must not repeat an order ID")
        if len({order.market for order in self.orders}) > 1:
            raise ValueError("an order page covers exactly one market")
        return self


class ExchangeTrade(DomainModel):
    """One own trade. ``side`` is deliberately not carried: its meaning is not confirmed."""

    fill: LiveFill
    client_order_id: UUID | None = None
    operator_id: OperatorId

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if self.fill.source != FillSource.REST_TRADES:
            raise ValueError("trade history fills must have source rest_trades")
        return self


class ExchangeTradePage(DomainModel):
    """One page of a market's trade history. ``found`` means the page itself was read."""

    outcome: ReadOutcome
    trades: tuple[ExchangeTrade, ...] = ()
    defect: PayloadDefect | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        _validate_page(self.outcome, self.defect, len(self.trades))
        keys = [
            (trade.fill.market, trade.fill.exchange_order_id, trade.fill.fill_id)
            for trade in self.trades
        ]
        if len(set(keys)) != len(keys):
            raise ValueError("a trade page must not repeat a fill identity")
        if len({trade.fill.market for trade in self.trades}) > 1:
            raise ValueError("a trade page covers exactly one market")
        return self


class ExchangeHistoryReader(Protocol):
    """Read-only order list and trade history. Time bounds are whole UTC milliseconds."""

    async def get_orders(
        self,
        market: str,
        *,
        limit: int,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> ExchangeOrderPage:
        """Read one page of own orders of one market."""
        ...

    async def get_trade_history(
        self, market: str, *, limit: int, start: datetime, end: datetime
    ) -> ExchangeTradePage:
        """Read one page of own trades of one market within at most 24 hours."""
        ...


class EntryPlacement(DomainModel):
    """A FOK limit buy. There is deliberately no group ID field."""

    market: Market
    client_order_id: UUID
    operator_id: LiveOperatorId
    amount: PositiveAmount
    limit_price: PositiveAmount
    side: Literal["buy"] = "buy"
    order_type: Literal["limit"] = "limit"
    time_in_force: Literal["FOK"] = "FOK"


class StopPlacement(DomainModel):
    """The single stop-loss sell of one entry. There is deliberately no group ID field."""

    market: Market
    client_order_id: UUID
    operator_id: LiveOperatorId
    amount: PositiveAmount
    trigger_price: PositiveAmount
    trigger_reference: TriggerReference
    side: Literal["sell"] = "sell"
    order_type: Literal["stop_loss"] = "stop_loss"
    trigger_type: Literal["price"] = "price"


class SubmitOutcome(StrEnum):
    # The exchange returned an order identity for this request.
    ACCEPTED = "accepted"
    # The exchange returned an error response; whether it is definitive is decided separately.
    REJECTED = "rejected"
    # Anything else: timeout, transport failure, unreadable or ambiguous response.
    UNKNOWN = "unknown"


class SubmitResult(DomainModel):
    outcome: SubmitOutcome
    exchange_order_id: ExternalId | None = None
    http_status: int | None = None
    error_code: int | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if (self.exchange_order_id is not None) != (self.outcome == SubmitOutcome.ACCEPTED):
            raise ValueError("an exchange order ID is present exactly when accepted")
        if self.outcome == SubmitOutcome.REJECTED and (
            self.http_status is None or self.error_code is None
        ):
            raise ValueError("a rejection states its HTTP status and error code")
        return self

    @property
    def definitively_rejected(self) -> bool:
        """Only a parsed HTTP 400 with an allow-listed error code (TASK-025D0, B-12)."""
        return (
            self.outcome == SubmitOutcome.REJECTED
            and self.http_status == DEFINITIVE_REJECTION_HTTP_STATUS
            and self.error_code in DEFINITIVE_REJECTION_CODES
        )


class ExchangeOrderWriter(Protocol):
    """Places exactly one order per call and never retries.

    An implementation reports every failure as a result; an exception is treated by the
    caller as an unknown outcome as well.
    """

    async def place_fok_entry(self, placement: EntryPlacement) -> SubmitResult: ...

    async def place_protective_stop(self, placement: StopPlacement) -> SubmitResult: ...
