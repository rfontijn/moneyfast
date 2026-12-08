"""Live proposals: the exact order terms an operator may approve (TASK-025E1).

A proposal is derived from one stored signal, an eligible risk assessment and the current
exchange rules. It never authorizes an order: only an explicit operator approval does, and
the approval repeats the risk assessment with fresh inputs (B-13).
"""

import hashlib
import json
from decimal import ROUND_FLOOR, Context, Decimal, localcontext
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import TypeAdapter, ValidationError, model_validator

from app.domain.market.step_rounding import (
    InvalidTradingValueError,
    RoundingDirection,
    round_to_step,
)
from app.domain.market.values import DomainModel, UtcDatetime
from app.live_trading.models import (
    Digest,
    EntryOrderSpec,
    FeeRate,
    LiveMarketTerms,
    Market,
    PositiveAmount,
    ProposalHash,
    TriggerReference,
)
from app.live_trading.rules import QUOTE_STEP, ZERO, entry_problems, max_entry_cost
from app.paper_trading.inputs import SignalKey
from app.risk.models import RiskAssessment, RiskAssessmentInput, RiskAssessmentStatus

_MARKET: TypeAdapter[str] = TypeAdapter(Market)

# The price the stop trigger watches. Fixed in code so every approval states it explicitly.
STOP_TRIGGER_REFERENCE = TriggerReference.LAST_TRADE


class LiveProposalStatus(StrEnum):
    PENDING = "pending"
    # The entry was reserved in the ledger; ``entry_id`` names it.
    APPROVED = "approved"
    CANCELLED = "cancelled"


class ProposalTerms(DomainModel):
    """The exact, unrounded terms of one FOK limit entry and its single stop."""

    market: Market
    amount: PositiveAmount
    limit_price: PositiveAmount
    max_total_cost: PositiveAmount
    stop_trigger: PositiveAmount
    trigger_reference: TriggerReference
    # A notification target only: never a sell order.
    take_profit: PositiveAmount
    max_taker_fee_rate: FeeRate

    @model_validator(mode="after")
    def validate_prices(self) -> Self:
        if not self.stop_trigger < self.limit_price < self.take_profit:
            raise ValueError("proposal prices must bracket the entry limit")
        return self


class LiveProposal(DomainModel):
    id: UUID
    proposal_hash: ProposalHash
    signal_key: SignalKey
    terms: ProposalTerms
    # SHA-256 of the risk input and assessment shown to the operator (B-13).
    risk_binding_hash: Digest
    risk_evaluated_at: UtcDatetime
    assessment: RiskAssessment
    status: LiveProposalStatus
    entry_id: UUID | None = None
    created_at: UtcDatetime
    expires_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def validate_lifecycle(self) -> Self:
        if self.assessment.status is not RiskAssessmentStatus.ELIGIBLE:
            raise ValueError("a live proposal requires an eligible assessment")
        if not self.risk_evaluated_at <= self.created_at < self.expires_at:
            raise ValueError("invalid proposal times")
        if self.updated_at < self.created_at:
            raise ValueError("a proposal cannot change before it was created")
        if (self.status is LiveProposalStatus.APPROVED) != (self.entry_id is not None):
            raise ValueError("exactly an approved proposal names its entry")
        return self

    def matches(self, spec: EntryOrderSpec) -> bool:
        terms = self.terms
        return (
            spec.market == terms.market
            and spec.amount == terms.amount
            and spec.limit_price == terms.limit_price
            and spec.max_taker_fee_rate == terms.max_taker_fee_rate
        )


def proposal_hash(
    proposal_id: UUID,
    key: SignalKey,
    terms: ProposalTerms,
    risk_binding: str,
    created_at: UtcDatetime,
) -> str:
    """SHA-256 over canonical JSON of everything the operator approves; unique per proposal.

    Amounts are written in normalized plain notation, so equal values always hash equally.
    """
    document = {
        "id": str(proposal_id),
        "signal_key": key.model_dump(mode="json"),
        "terms": {
            name: _plain(value) if isinstance(value, Decimal) else str(value)
            for name, value in terms.model_dump().items()
        },
        "risk_binding_hash": risk_binding,
        "created_at": created_at.isoformat(),
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _plain(value: Decimal) -> str:
    with localcontext(Context(prec=160)):
        return format(value.normalize(), "f")


def build_terms(
    data: RiskAssessmentInput,
    assessment: RiskAssessment,
    market_terms: LiveMarketTerms,
    available_quote: Decimal,
) -> ProposalTerms | tuple[str, ...]:
    """Derive exact order terms, or the reasons why none can be proposed.

    Prices move only in the safe direction: the limit and the stop round up to the tick. The
    amount is the assessed quantity, floored to the market decimals and to the remaining cap
    with one cent to spare for the rounded-up cost. Nothing is rounded later (B-03).
    """
    if assessment.status is not RiskAssessmentStatus.ELIGIBLE:
        return assessment.reasons
    quantity, entry_fill = assessment.quantity, assessment.estimated_entry_fill
    fee = data.fee_rates.taker_fee_rate
    if quantity is None or entry_fill is None or fee is None:
        return ("assessment_incomplete",)
    instrument = data.instrument
    try:
        market = _MARKET.validate_python(f"{instrument.base_asset}-{instrument.quote_asset}")
    except ValidationError:
        return ("market_not_supported",)
    if market_terms.market != market:
        return ("market_mismatch",)
    if not market_terms.trading:
        return ("market_not_trading",)

    tick = market_terms.tick_size
    step = Decimal(1).scaleb(-market_terms.quantity_decimals)
    try:
        limit_price = round_to_step(entry_fill, tick, RoundingDirection.UP)
        stop_trigger = round_to_step(data.signal.stop_loss, tick, RoundingDirection.UP)
        take_profit = data.signal.take_profit
        if not stop_trigger < limit_price < take_profit:
            return ("price_levels_invalid",)
        budget = available_quote - QUOTE_STEP
        if budget <= ZERO:
            return ("allocation_insufficient",)
        with localcontext(Context(prec=64, rounding=ROUND_FLOOR)):
            affordable = budget / (limit_price * (1 + fee))
        amount = round_to_step(min(quantity, affordable), step, RoundingDirection.DOWN)
    except InvalidTradingValueError:
        return ("amount_rounds_to_zero",)

    try:
        spec = EntryOrderSpec(
            id=UUID(int=0),
            client_order_id=UUID(int=0),
            market=market,
            amount=amount,
            limit_price=limit_price,
            max_taker_fee_rate=fee,
        )
        cost = max_entry_cost(spec)
        if cost > available_quote:
            return ("allocation_insufficient",)
        problems = entry_problems(
            market=market,
            amount=amount,
            limit_price=limit_price,
            stop_trigger=stop_trigger,
            max_taker_fee_rate=fee,
            terms=market_terms,
        )
        if problems:
            return problems
        return ProposalTerms(
            market=market,
            amount=amount,
            limit_price=limit_price,
            max_total_cost=cost,
            stop_trigger=stop_trigger,
            trigger_reference=STOP_TRIGGER_REFERENCE,
            take_profit=take_profit,
            max_taker_fee_rate=fee,
        )
    except ValidationError:
        # A value the live contracts cannot hold exactly is refused, never rounded (B-03).
        return ("terms_not_representable",)
