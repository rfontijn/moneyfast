"""Immutable paper-only proposal states; not an authorization boundary."""

from decimal import DecimalException
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.market import DataSourceId, FeeRate, InstrumentId, TradeSide
from app.domain.market.values import (
    AssetCode,
    DomainModel,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.paper_trading.calculations import entry_amounts
from app.risk import RiskAssessment, RiskAssessmentInput, RiskAssessmentStatus, RiskLimits


class PaperTradingPolicy(DomainModel):
    max_signal_age_seconds: Annotated[int, Field(gt=0)]
    max_proposal_age_seconds: Annotated[int, Field(gt=0)]


class PaperProposalStatus(StrEnum):
    PENDING = "pending"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class SimulatedFill(DomainModel):
    """Synthetic BUY at an estimated entry, not an actual market execution."""

    mode: Literal["paper"] = "paper"
    side: Literal[TradeSide.BUY] = TradeSide.BUY
    proposal_id: UUID
    instrument_id: InstrumentId
    source: DataSourceId
    quote_asset: AssetCode
    filled_at: UtcDatetime
    quantity: PositiveDecimal
    price: PositiveDecimal
    fee_rate: FeeRate
    notional: PositiveDecimal
    fee: NonNegativeDecimal
    total_cost: PositiveDecimal

    @model_validator(mode="after")
    def _validate_amounts(self) -> Self:
        try:
            amounts = entry_amounts(self.quantity, self.price, self.fee_rate)
        except DecimalException as exc:
            raise ValueError("fill arithmetic is not supported") from exc
        if (self.notional, self.fee, self.total_cost) != amounts:
            raise ValueError("fill amounts must exactly match quantity, price and fee rate")
        return self


class PaperProposal(DomainModel):
    """An immutable state value; old copies can be replayed without a durable store."""

    proposal_id: UUID
    status: PaperProposalStatus
    policy: PaperTradingPolicy
    risk_limits: RiskLimits
    initial_input: RiskAssessmentInput
    assessment: RiskAssessment
    created_at: UtcDatetime
    updated_at: UtcDatetime
    approval_input: RiskAssessmentInput | None = None
    fill: SimulatedFill | None = None
    reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_state(self) -> Self:
        if self.assessment.status is not RiskAssessmentStatus.ELIGIBLE:
            raise ValueError("a proposal requires an eligible initial assessment")
        if self.created_at != self.initial_input.evaluated_at:
            raise ValueError("created_at must equal the initial evaluation time")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        if self.status is PaperProposalStatus.PENDING and self.updated_at != self.created_at:
            raise ValueError("a pending proposal retains its creation time")
        attempted = self.status in (PaperProposalStatus.FILLED, PaperProposalStatus.REJECTED)
        if attempted != (self.approval_input is not None):
            raise ValueError("filled and rejected states require approval input exclusively")
        if self.approval_input is not None:
            if self.approval_input.evaluated_at != self.updated_at:
                raise ValueError("approval time must equal updated_at")
            if self.approval_input.signal != self.initial_input.signal:
                raise ValueError("approval must use the original signal")
            if self.approval_input.instrument != self.initial_input.instrument:
                raise ValueError("approval must use the original instrument")
        if (self.status is PaperProposalStatus.REJECTED) != bool(self.reasons):
            raise ValueError("only a rejected proposal has nonempty reasons")
        if (self.status is PaperProposalStatus.FILLED) != (self.fill is not None):
            raise ValueError("only a filled proposal has a fill")
        if self.fill is not None:
            fill = self.fill
            data = self.initial_input
            if (
                fill.proposal_id != self.proposal_id
                or fill.instrument_id != data.instrument.id
                or fill.source != data.signal.source
                or fill.quote_asset != data.instrument.quote_asset
                or fill.filled_at != self.updated_at
                or fill.quantity != self.assessment.quantity
                or fill.price != self.assessment.estimated_entry_fill
                or fill.fee_rate != data.fee_rates.taker_fee_rate
            ):
                raise ValueError("fill must match the proposal identity and financial terms")
        return self


class PaperProposalResult(DomainModel):
    """Creation either produces a pending proposal or explicit rejection reasons."""

    proposal: PaperProposal | None
    reasons: tuple[str, ...]

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if self.proposal is None:
            if not self.reasons:
                raise ValueError("an unsuccessful proposal requires reasons")
        elif self.reasons or self.proposal.status is not PaperProposalStatus.PENDING:
            raise ValueError("successful creation requires a pending proposal and no reasons")
        return self
