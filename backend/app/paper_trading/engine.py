"""Pure proposal transitions with explicit approval and fresh risk assessment."""

from datetime import datetime
from decimal import DecimalException
from uuid import UUID

from pydantic import TypeAdapter

from app.domain.market import InvalidTradingValueError, RoundingDirection, round_price
from app.domain.market.values import UtcDatetime
from app.paper_trading.calculations import entry_amounts
from app.paper_trading.models import (
    PaperProposal,
    PaperProposalResult,
    PaperProposalStatus,
    PaperTradingPolicy,
    SimulatedFill,
)
from app.risk import (
    RiskAssessment,
    RiskAssessmentInput,
    RiskAssessmentStatus,
    RiskEngine,
    RiskLimits,
)

_UTC_DATETIME = TypeAdapter(UtcDatetime)


def _age_reason(
    observed_at: datetime, evaluated_at: datetime, maximum_seconds: int, name: str
) -> str | None:
    age = evaluated_at - observed_at
    microseconds = (age.days * 86400 + age.seconds) * 1000000 + age.microseconds
    if microseconds < 0:
        return f"timestamp_future:{name}"
    if microseconds > maximum_seconds * 1000000:
        return f"data_stale:{name}"
    return None


def _assess(
    data: RiskAssessmentInput, limits: RiskLimits, policy: PaperTradingPolicy
) -> tuple[RiskAssessment, tuple[str, ...]]:
    assessment = RiskEngine(limits).assess(data)
    if assessment.status is RiskAssessmentStatus.REJECTED:
        return assessment, assessment.reasons
    reason = _age_reason(
        data.signal.signal_time, data.evaluated_at, policy.max_signal_age_seconds, "signal"
    )
    if reason is not None:
        return assessment, (reason,)
    try:
        stop = round_price(data.signal.stop_loss, data.trading_rules, RoundingDirection.DOWN)
        target = round_price(data.signal.take_profit, data.trading_rules, RoundingDirection.DOWN)
    except InvalidTradingValueError:
        return assessment, ("step_rounding_not_supported",)
    except DecimalException:
        return assessment, ("arithmetic_not_supported",)
    bid = data.ticker.best_bid
    assert bid is not None
    if not stop < bid < target:
        return assessment, ("price_levels_not_around_bid",)
    return assessment, ()


def create_proposal(
    proposal_id: UUID,
    data: RiskAssessmentInput,
    limits: RiskLimits,
    policy: PaperTradingPolicy,
) -> PaperProposalResult:
    """Risk-assess the input; never simulate a fill during proposal creation."""
    assessment, reasons = _assess(data, limits, policy)
    if reasons:
        return PaperProposalResult(proposal=None, reasons=reasons)
    return PaperProposalResult(
        proposal=PaperProposal(
            proposal_id=proposal_id,
            status=PaperProposalStatus.PENDING,
            policy=policy,
            risk_limits=limits,
            initial_input=data,
            assessment=assessment,
            created_at=data.evaluated_at,
            updated_at=data.evaluated_at,
        ),
        reasons=(),
    )


def _require_pending(proposal: PaperProposal, proposal_id: UUID, at: datetime) -> None:
    if proposal_id != proposal.proposal_id:
        raise ValueError("proposal_id does not match the proposal")
    if proposal.status is not PaperProposalStatus.PENDING:
        raise ValueError("only a pending proposal can transition")
    if at < proposal.created_at:
        raise ValueError("transition time must not precede proposal creation")


def _transition(
    proposal: PaperProposal,
    status: PaperProposalStatus,
    at: datetime,
    *,
    approval_input: RiskAssessmentInput | None = None,
    fill: SimulatedFill | None = None,
    reasons: tuple[str, ...] = (),
) -> PaperProposal:
    return PaperProposal(
        proposal_id=proposal.proposal_id,
        status=status,
        policy=proposal.policy,
        risk_limits=proposal.risk_limits,
        initial_input=proposal.initial_input,
        assessment=proposal.assessment,
        created_at=proposal.created_at,
        updated_at=at,
        approval_input=approval_input,
        fill=fill,
        reasons=reasons,
    )


def _same_terms(
    proposal: PaperProposal, data: RiskAssessmentInput, assessment: RiskAssessment
) -> bool:
    old = proposal.initial_input
    return (
        assessment == proposal.assessment
        and data.fee_rates.origin == old.fee_rates.origin
        and data.fee_rates.taker_fee_rate == old.fee_rates.taker_fee_rate
        and data.trading_rules.price_step == old.trading_rules.price_step
        and data.trading_rules.quantity_step == old.trading_rules.quantity_step
        and data.trading_rules.minimum_base_quantity == old.trading_rules.minimum_base_quantity
        and data.trading_rules.minimum_quote_notional == old.trading_rules.minimum_quote_notional
    )


def approve_proposal(
    proposal: PaperProposal, proposal_id: UUID, data: RiskAssessmentInput
) -> PaperProposal:
    """Explicitly approve matching terms; return filled or terminally rejected state."""
    _require_pending(proposal, proposal_id, data.evaluated_at)
    if data.signal != proposal.initial_input.signal:
        raise ValueError("approval must use the original signal")
    if data.instrument != proposal.initial_input.instrument:
        raise ValueError("approval must use the original instrument")
    reason = _age_reason(
        proposal.created_at,
        data.evaluated_at,
        proposal.policy.max_proposal_age_seconds,
        "proposal",
    )
    if reason is not None:
        return _transition(
            proposal,
            PaperProposalStatus.REJECTED,
            data.evaluated_at,
            approval_input=data,
            reasons=(reason,),
        )
    assessment, reasons = _assess(data, proposal.risk_limits, proposal.policy)
    if not reasons and not _same_terms(proposal, data, assessment):
        reasons = ("financial_terms_changed",)
    if reasons:
        return _transition(
            proposal,
            PaperProposalStatus.REJECTED,
            data.evaluated_at,
            approval_input=data,
            reasons=reasons,
        )
    quantity = assessment.quantity
    price = assessment.estimated_entry_fill
    fee_rate = data.fee_rates.taker_fee_rate
    assert quantity is not None and price is not None and fee_rate is not None
    try:
        notional, fee, total_cost = entry_amounts(quantity, price, fee_rate)
    except DecimalException:
        return _transition(
            proposal,
            PaperProposalStatus.REJECTED,
            data.evaluated_at,
            approval_input=data,
            reasons=("arithmetic_not_supported",),
        )
    fill = SimulatedFill(
        proposal_id=proposal.proposal_id,
        instrument_id=data.instrument.id,
        source=data.signal.source,
        quote_asset=data.instrument.quote_asset,
        filled_at=data.evaluated_at,
        quantity=quantity,
        price=price,
        fee_rate=fee_rate,
        notional=notional,
        fee=fee,
        total_cost=total_cost,
    )
    return _transition(
        proposal,
        PaperProposalStatus.FILLED,
        data.evaluated_at,
        approval_input=data,
        fill=fill,
    )


def cancel_proposal(
    proposal: PaperProposal, proposal_id: UUID, cancelled_at: datetime
) -> PaperProposal:
    """Cancel a pending proposal; no fill is generated or account state changed."""
    cancelled_at = _UTC_DATETIME.validate_python(cancelled_at, strict=True)
    _require_pending(proposal, proposal_id, cancelled_at)
    return _transition(proposal, PaperProposalStatus.CANCELLED, cancelled_at)
