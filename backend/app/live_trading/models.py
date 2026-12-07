from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from app.domain.market.values import (
    AssetCode,
    DomainModel,
    ExternalId,
    FiniteDecimal,
    NonNegativeDecimal,
    UtcDatetime,
)

Market = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{1,20}-EUR$")]
PositiveAmount = Annotated[
    Decimal, Field(gt=0, max_digits=38, decimal_places=18, allow_inf_nan=False)
]
NonNegativeAmount = Annotated[
    Decimal, Field(ge=0, max_digits=38, decimal_places=18, allow_inf_nan=False)
]
FeeRate = Annotated[NonNegativeAmount, Field(lt=1)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
ProposalHash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class TradingStatus(StrEnum):
    DISABLED = "disabled"
    ARMED = "armed"
    BLOCKED = "blocked"


class OrderRole(StrEnum):
    ENTRY = "entry"
    PROTECTIVE_STOP = "protective_stop"


class OrderStatus(StrEnum):
    PREPARED = "prepared"
    SUBMITTING = "submitting"
    UNKNOWN = "unknown"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"


class ExchangeStatus(StrEnum):
    NEW = "new"
    AWAITING_TRIGGER = "awaiting_trigger"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"


class TriggerReference(StrEnum):
    LAST_TRADE = "last_trade"
    BEST_BID = "best_bid"
    BEST_ASK = "best_ask"
    MID_PRICE = "mid_price"


class FillSource(StrEnum):
    REST_TRADES = "rest_trades"
    REST_ORDER = "rest_order"
    WS_FILL = "ws_fill"


class PositionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    NEEDS_REVIEW = "needs_review"


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    CONVERTED = "converted"
    RELEASED = "released"
    HELD = "held"


class IncidentType(StrEnum):
    UNKNOWN_SUBMIT = "unknown_submit"
    ORDER_CONFLICT = "order_conflict"
    FILL_CONFLICT = "fill_conflict"
    FEE_CURRENCY = "fee_currency"
    ORDER_TOTALS = "order_totals"
    ENTRY_TERMS = "entry_terms"
    POSITION_BALANCE = "position_balance"
    PROTECTION = "protection"
    ALLOCATION = "allocation"


class LiveTradingState(DomainModel):
    status: TradingStatus = TradingStatus.DISABLED
    block_reasons: tuple[IncidentType, ...] = ()

    @model_validator(mode="after")
    def validate_block_reasons(self) -> Self:
        if self.block_reasons and self.status != TradingStatus.BLOCKED:
            raise ValueError("open block reasons require blocked state")
        return self


class LiveAllocationPolicy(DomainModel):
    cap_quote: PositiveAmount
    quote_asset: Literal["EUR"] = "EUR"


class LiveApproval(DomainModel):
    proposal_hash: ProposalHash
    operator_id: ExternalId
    market: Market
    amount: PositiveAmount
    max_limit_price: PositiveAmount
    max_total_cost: PositiveAmount
    stop_trigger: PositiveAmount
    trigger_reference: TriggerReference
    take_profit: PositiveAmount
    expires_at: UtcDatetime
    approved_at: UtcDatetime

    @model_validator(mode="after")
    def validate_terms(self) -> Self:
        if self.expires_at <= self.approved_at:
            raise ValueError("approval must expire after it was granted")
        if not self.stop_trigger < self.max_limit_price < self.take_profit:
            raise ValueError("approval prices must bracket the entry limit")
        return self


class EntryOrderSpec(DomainModel):
    id: UUID
    client_order_id: UUID
    market: Market
    amount: PositiveAmount
    limit_price: PositiveAmount
    max_taker_fee_rate: FeeRate
    order_type: Literal["limit"] = "limit"
    time_in_force: Literal["FOK"] = "FOK"


class LiveOrder(DomainModel):
    id: UUID
    client_order_id: UUID
    market: Market
    exchange_order_id: ExternalId | None = None
    role: OrderRole
    side: Literal["buy", "sell"]
    order_type: Literal["limit", "stop_loss"]
    time_in_force: Literal["FOK"] | None = None
    amount: PositiveAmount
    limit_price: PositiveAmount | None = None
    trigger_price: PositiveAmount | None = None
    trigger_reference: TriggerReference | None = None
    approval_hash: ProposalHash | None = None
    entry_id: UUID | None = None
    status: OrderStatus
    exchange_status: ExchangeStatus | None = None
    totals_pending: bool = False
    restatement_reason: Reason | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        if self.role == OrderRole.ENTRY:
            valid = (
                self.side == "buy"
                and self.order_type == "limit"
                and self.time_in_force == "FOK"
                and self.limit_price is not None
                and self.approval_hash is not None
                and self.entry_id is None
                and self.trigger_price is None
                and self.trigger_reference is None
            )
        else:
            valid = (
                self.side == "sell"
                and self.order_type == "stop_loss"
                and self.time_in_force is None
                and self.limit_price is None
                and self.approval_hash is None
                and self.entry_id is not None
                and self.trigger_price is not None
                and self.trigger_reference is not None
            )
        if not valid:
            raise ValueError("invalid live order terms for role")
        return self


class LiveFill(DomainModel):
    market: Market
    exchange_order_id: ExternalId
    fill_id: ExternalId
    amount: PositiveAmount
    price: PositiveAmount
    taker: bool
    settled: bool
    fee: NonNegativeAmount | None = None
    fee_currency: AssetCode | None = None
    source: FillSource
    executed_at: UtcDatetime

    @model_validator(mode="after")
    def validate_fee(self) -> Self:
        if self.settled:
            if self.fee is None or self.fee_currency is None:
                raise ValueError("settled fills require fee and fee currency")
        elif self.fee is not None or self.fee_currency is not None:
            raise ValueError("unsettled fills cannot state fees")
        return self


class OrderSnapshot(DomainModel):
    order_id: UUID
    client_order_id: UUID
    market: Market
    exchange_order_id: ExternalId
    status: ExchangeStatus
    filled_amount: NonNegativeAmount
    amount_remaining: NonNegativeAmount
    fee_paid: NonNegativeAmount | None = None
    fee_currency: AssetCode | None = None
    restatement_reason: Reason | None = None
    observed_at: UtcDatetime


class LivePosition(DomainModel):
    entry_id: UUID
    net_base: FiniteDecimal
    cost_quote: NonNegativeDecimal
    protected_base: NonNegativeDecimal
    status: PositionStatus


class AllocationReservation(DomainModel):
    entry_id: UUID
    maximum_quote: PositiveAmount
    reserved_quote: NonNegativeDecimal
    max_taker_fee_rate: FeeRate
    status: ReservationStatus


class ReconciliationIncident(DomainModel):
    id: UUID
    kind: IncidentType
    severity: Literal["critical"] = "critical"
    order_id: UUID | None = None
    fill_id: ExternalId | None = None
    description: Reason
    opened_at: UtcDatetime
    resolved_at: UtcDatetime | None = None
    resolution_reason: Reason | None = None
