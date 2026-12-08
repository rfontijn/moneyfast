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
from app.live_trading.limits import APPROVAL_MAX_TTL, PROTECTION_MAX_WINDOW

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
# A lowercase hexadecimal SHA-256 digest.
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
# The Bitvavo ``operatorId`` that ScalpAI sends: a positive signed 64-bit integer (S9).
LiveOperatorId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
QuantityDecimals = Annotated[int, Field(strict=True, ge=0, le=18)]
LiveOrderType = Literal["limit", "stop_loss"]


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
    # Definitively rejected by the exchange (B-12); never linked to an exchange order.
    REJECTED = "rejected"
    # An unknown order the operator confirmed never reached the exchange (TASK-025E1).
    RELEASED = "released"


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
    """One explicit, time-bound operator approval of exactly one entry and its single stop."""

    proposal_hash: ProposalHash
    # The human operator who approved; never sent to the exchange.
    approved_by: ExternalId
    # The ScalpAI Bitvavo ``operatorId`` sent with every order of this approval.
    operator_id: LiveOperatorId
    market: Market
    amount: PositiveAmount
    max_limit_price: PositiveAmount
    max_total_cost: PositiveAmount
    stop_trigger: PositiveAmount
    trigger_reference: TriggerReference
    # A notification target only: never a sell order.
    take_profit: PositiveAmount
    # SHA-256 of the risk input and assessment the operator saw (B-13).
    risk_binding_hash: Digest
    risk_evaluated_at: UtcDatetime
    # The single protective stop may cover at most this base amount, before this time (B-14).
    max_protect_base: PositiveAmount
    protection_deadline: UtcDatetime
    expires_at: UtcDatetime
    approved_at: UtcDatetime

    @model_validator(mode="after")
    def validate_terms(self) -> Self:
        if self.expires_at <= self.approved_at:
            raise ValueError("approval must expire after it was granted")
        if self.expires_at - self.approved_at > APPROVAL_MAX_TTL:
            raise ValueError("approval validity exceeds the maximum")
        if self.risk_evaluated_at > self.approved_at:
            raise ValueError("the approved risk assessment must precede the approval")
        if not self.expires_at < self.protection_deadline:
            raise ValueError("the protection deadline must follow the approval expiry")
        if self.protection_deadline - self.approved_at > PROTECTION_MAX_WINDOW:
            raise ValueError("the protection deadline exceeds the maximum window")
        if self.max_protect_base > self.amount:
            raise ValueError("the protected amount cannot exceed the entry amount")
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
    # SHA-256 of the fresh risk input and assessment at submission; entries only (B-13).
    risk_hash: Digest | None = None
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
                and self.risk_hash is None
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


class LiveMarketTerms(DomainModel):
    """Current exchange rules of one market, as needed to place the entry and its stop.

    Provider-neutral: ``order_types`` uses ScalpAI's order type names. ``observed_at`` is
    when the terms were read; it proves nothing about any other time.
    """

    market: Market
    observed_at: UtcDatetime
    trading: bool
    tick_size: PositiveAmount
    quantity_decimals: QuantityDecimals
    min_base: PositiveAmount
    min_quote: PositiveAmount
    order_types: frozenset[LiveOrderType]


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


class LivePortfolio(DomainModel):
    """Read-only ledger figures for one live risk assessment, all in EUR.

    ``available_quote`` is the remaining cap and may be negative. ``daily_loss`` sums the
    realised losses of positions closed today (UTC) from REST fills; gains never offset it.
    """

    cap_quote: PositiveAmount
    available_quote: FiniteDecimal
    daily_loss: NonNegativeDecimal
    open_positions: Annotated[int, Field(strict=True, ge=0)]
    instrument_exposure: NonNegativeDecimal


class ProtectionView(DomainModel):
    """Read-only state used to decide on the single protective stop of one entry."""

    entry: LiveOrder
    approval: LiveApproval
    # The reconciled net base position; ``None`` when no fill created a position.
    net_base: FiniteDecimal | None
    has_stop: bool
    fills_settled: bool


class PositionOverview(DomainModel):
    """Read only: one live position with its entry, approval and single protective stop."""

    entry: LiveOrder
    position: LivePosition
    # ``None`` only for an entry whose approval record is missing, which the ledger refuses.
    approval: LiveApproval | None
    stop: LiveOrder | None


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
