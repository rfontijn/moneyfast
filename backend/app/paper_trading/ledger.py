"""Pure, conservative valuation of a persistent paper account; no market prices or clock."""

from collections.abc import Sequence
from datetime import UTC, datetime, time
from decimal import Decimal, DecimalException, localcontext
from typing import Self
from uuid import UUID

from pydantic import model_validator

from app.domain.market import DataSourceId, FeeRate, InstrumentId
from app.domain.market.values import (
    AssetCode,
    DomainModel,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.paper_trading.calculations import entry_amounts, exact_context, stop_value
from app.paper_trading.models import PaperProposal, PaperProposalStatus
from app.risk import PortfolioRiskSnapshot


class PaperLedgerError(RuntimeError):
    """Stored paper state is inconsistent or cannot be valued; nothing is assessed."""


class PaperAccount(DomainModel):
    """Paper cash of one quote currency; never an exchange balance."""

    quote_asset: AssetCode
    initial_cash: PositiveDecimal
    cash: NonNegativeDecimal
    opened_at: UtcDatetime


class PaperPosition(DomainModel):
    """An open paper position from a simulated fill, valued only at its estimated stop."""

    proposal_id: UUID
    instrument_id: InstrumentId
    source: DataSourceId
    quote_asset: AssetCode
    filled_at: UtcDatetime
    quantity: PositiveDecimal
    entry_price: PositiveDecimal
    fee_rate: FeeRate
    notional: PositiveDecimal
    fee: NonNegativeDecimal
    total_cost: PositiveDecimal
    stop_fill: PositiveDecimal
    stop_value: NonNegativeDecimal

    @model_validator(mode="after")
    def _validate_amounts(self) -> Self:
        try:
            amounts = entry_amounts(self.quantity, self.entry_price, self.fee_rate)
            value = stop_value(self.quantity, self.stop_fill, self.fee_rate)
        except DecimalException as exc:
            raise ValueError("position arithmetic is not supported") from exc
        if (self.notional, self.fee, self.total_cost) != amounts:
            raise ValueError("position amounts must exactly match quantity, price and fee rate")
        if self.stop_value != value:
            raise ValueError("stop_value must exactly match quantity, stop fill and fee rate")
        return self


def position_from_proposal(proposal: PaperProposal) -> PaperPosition:
    """The open position of a filled proposal, valued at its estimated stop fill."""
    fill = proposal.fill
    stop_fill = proposal.assessment.estimated_stop_fill
    if proposal.status is not PaperProposalStatus.FILLED or fill is None:
        raise ValueError("only a filled proposal has a position")
    assert stop_fill is not None
    return PaperPosition(
        proposal_id=fill.proposal_id,
        instrument_id=fill.instrument_id,
        source=fill.source,
        quote_asset=fill.quote_asset,
        filled_at=fill.filled_at,
        quantity=fill.quantity,
        entry_price=fill.price,
        fee_rate=fill.fee_rate,
        notional=fill.notional,
        fee=fill.fee,
        total_cost=fill.total_cost,
        stop_fill=stop_fill,
        stop_value=stop_value(fill.quantity, stop_fill, fill.fee_rate),
    )


def day_start(evaluated_at: datetime) -> datetime:
    """00:00 UTC of the risk day that contains ``evaluated_at``."""
    return datetime.combine(evaluated_at.astimezone(UTC).date(), time(), tzinfo=UTC)


def portfolio_snapshot(
    account: PaperAccount,
    positions: Sequence[PaperPosition],
    instrument_id: InstrumentId,
    evaluated_at: datetime,
) -> PortfolioRiskSnapshot:
    """Derive the risk portfolio from stored paper state, valuing positions at their stop.

    Equity is cash plus the net stop proceeds of every open position. Day-start equity is
    the same valuation over the fills before 00:00 UTC of the evaluation day, or the initial
    cash when the account was opened on that day. There is no market valuation and no gap
    beyond the stop is modelled.
    """
    if any(position.quote_asset != account.quote_asset for position in positions):
        raise PaperLedgerError("a position does not belong to the account")
    if evaluated_at < account.opened_at or any(
        position.filled_at > evaluated_at for position in positions
    ):
        raise ValueError("evaluation time must not precede recorded account activity")
    start = day_start(evaluated_at)
    with localcontext(exact_context()):
        zero = Decimal(0)
        spent = sum((position.total_cost for position in positions), zero)
        if account.cash != account.initial_cash - spent:
            raise PaperLedgerError("cash does not equal initial cash minus position costs")
        equity = account.cash + sum((position.stop_value for position in positions), zero)
        if account.opened_at >= start:
            day_start_equity = account.initial_cash
        else:
            earlier = [position for position in positions if position.filled_at < start]
            day_start_equity = (
                account.initial_cash
                - sum((position.total_cost for position in earlier), zero)
                + sum((position.stop_value for position in earlier), zero)
            )
        exposure = sum(
            (
                position.total_cost
                for position in positions
                if position.instrument_id == instrument_id
            ),
            zero,
        )
        daily_loss = max(zero, day_start_equity - equity)
    if equity <= 0 or day_start_equity <= 0:
        raise PaperLedgerError("account equity is not positive")
    return PortfolioRiskSnapshot(
        quote_asset=account.quote_asset,
        equity=equity,
        day_start_equity=day_start_equity,
        available_quote_balance=account.cash,
        daily_loss=daily_loss,
        open_positions=len(positions),
        instrument_exposure=exposure,
    )
