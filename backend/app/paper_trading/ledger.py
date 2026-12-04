"""Pure, conservative valuation of a persistent paper account; no market prices or clock."""

from collections.abc import Sequence
from datetime import UTC, datetime, time
from decimal import Decimal, DecimalException, localcontext
from typing import Self
from uuid import UUID

from pydantic import model_validator

from app.domain.market import DataSourceId, FeeRate, FeeRateOrigin, InstrumentId, MarketType
from app.domain.market.values import (
    AssetCode,
    DomainModel,
    FiniteDecimal,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.paper_trading.calculations import entry_amounts, exact_context, exit_amounts, stop_value
from app.paper_trading.closing import PaperCloseRequest, PaperPositionStatus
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
    last_activity_at: UtcDatetime

    @model_validator(mode="after")
    def _validate_activity(self) -> Self:
        if self.last_activity_at < self.opened_at:
            raise ValueError("last_activity_at must not precede opened_at")
        return self


class PaperPosition(DomainModel):
    """A paper position, valued at its stop while open and at net proceeds when closed."""

    status: PaperPositionStatus = PaperPositionStatus.OPEN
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
    close_id: UUID | None = None
    closed_at: UtcDatetime | None = None
    price_observed_at: UtcDatetime | None = None
    exit_price: PositiveDecimal | None = None
    exit_fee_rate: FeeRate | None = None
    exit_notional: PositiveDecimal | None = None
    exit_fee: NonNegativeDecimal | None = None
    net_proceeds: NonNegativeDecimal | None = None
    realized_pnl: FiniteDecimal | None = None
    close_request: PaperCloseRequest | None = None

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
        closing_fields = (
            self.close_id,
            self.closed_at,
            self.price_observed_at,
            self.exit_price,
            self.exit_fee_rate,
            self.exit_notional,
            self.exit_fee,
            self.net_proceeds,
            self.realized_pnl,
            self.close_request,
        )
        if self.status is PaperPositionStatus.OPEN:
            if any(field is not None for field in closing_fields):
                raise ValueError("an open position has no closing fields")
            return self
        if any(field is None for field in closing_fields):
            raise ValueError("a closed position requires all closing fields")
        assert self.closed_at is not None
        assert self.price_observed_at is not None
        assert self.close_request is not None
        assert self.close_id is not None
        assert self.exit_price is not None
        assert self.exit_fee_rate is not None
        assert self.exit_notional is not None
        assert self.exit_fee is not None
        assert self.net_proceeds is not None
        assert self.realized_pnl is not None
        try:
            exit_values = exit_amounts(
                self.quantity, self.exit_price, self.exit_fee_rate, self.total_cost
            )
        except DecimalException as exc:
            raise ValueError("position exit arithmetic is not supported") from exc
        if not self.filled_at <= self.price_observed_at <= self.closed_at:
            raise ValueError("position close timestamps must be chronological")
        if (
            self.close_request.close_id != self.close_id
            or self.close_request.evaluated_at != self.closed_at
            or self.close_request.price_observed_at != self.price_observed_at
            or self.close_request.fee_rates.taker_fee_rate != self.exit_fee_rate
            or self.close_request.instrument.id != self.instrument_id
            or self.close_request.instrument.quote_asset != self.quote_asset
            or self.close_request.instrument.market_type is not MarketType.CRYPTO_SPOT
            or self.close_request.trading_rules.instrument_id != self.instrument_id
            or self.close_request.trading_rules.source != self.source
            or self.close_request.fee_rates.source != self.source
            or self.close_request.fee_rates.origin is not FeeRateOrigin.ACCOUNT
            or self.close_request.fee_rates.taker_fee_rate is None
        ):
            raise ValueError("close request must match the stored closing fields")
        if (
            self.exit_notional,
            self.exit_fee,
            self.net_proceeds,
            self.realized_pnl,
        ) != exit_values:
            raise ValueError("exit amounts must exactly match the position and close terms")
        return self


class PaperAccountSummary(DomainModel):
    account: PaperAccount
    open_positions: tuple[PaperPosition, ...]
    closed_positions: tuple[PaperPosition, ...]
    realized_pnl: FiniteDecimal

    @model_validator(mode="after")
    def _validate_summary(self) -> Self:
        if any(position.status is not PaperPositionStatus.OPEN for position in self.open_positions):
            raise ValueError("open_positions contains a closed position")
        if any(
            position.status is not PaperPositionStatus.CLOSED for position in self.closed_positions
        ):
            raise ValueError("closed_positions contains an open position")
        realized_values: list[Decimal] = []
        for position in self.closed_positions:
            assert position.realized_pnl is not None
            realized_values.append(position.realized_pnl)
        with localcontext(exact_context()):
            realized = sum(realized_values, Decimal(0))
        if self.realized_pnl != realized:
            raise ValueError("realized_pnl must equal the sum of closed position PnL")
        return self


def validate_cash_invariant(account: PaperAccount, positions: Sequence[PaperPosition]) -> None:
    """Raise if cash does not equal initial cash plus realized proceeds less entry costs."""
    with localcontext(exact_context()):
        spent = sum((position.total_cost for position in positions), Decimal(0))
        proceeds_values: list[Decimal] = []
        for position in positions:
            if position.status is PaperPositionStatus.CLOSED:
                assert position.net_proceeds is not None
                proceeds_values.append(position.net_proceeds)
        proceeds = sum(proceeds_values, Decimal(0))
        expected = account.initial_cash - spent + proceeds
    if account.cash != expected:
        raise PaperLedgerError("cash does not match the stored positions")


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
        position.filled_at > evaluated_at
        or (position.closed_at is not None and position.closed_at > evaluated_at)
        for position in positions
    ):
        raise ValueError("evaluation time must not precede recorded account activity")
    start = day_start(evaluated_at)
    validate_cash_invariant(account, positions)
    with localcontext(exact_context()):
        zero = Decimal(0)
        open_positions = [
            position for position in positions if position.status is PaperPositionStatus.OPEN
        ]
        equity = account.cash + sum((position.stop_value for position in open_positions), zero)
        if account.opened_at >= start:
            day_start_equity = account.initial_cash
        else:
            day_start_equity = account.initial_cash
            for position in positions:
                if position.filled_at < start:
                    day_start_equity -= position.total_cost
                    if (
                        position.status is PaperPositionStatus.CLOSED
                        and position.closed_at is not None
                        and position.closed_at < start
                    ):
                        assert position.net_proceeds is not None
                        day_start_equity += position.net_proceeds
                    else:
                        day_start_equity += position.stop_value
        exposure = sum(
            (
                position.total_cost
                for position in open_positions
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
        open_positions=len(open_positions),
        instrument_exposure=exposure,
    )


def account_summary(
    account: PaperAccount, positions: Sequence[PaperPosition]
) -> PaperAccountSummary:
    if any(position.quote_asset != account.quote_asset for position in positions):
        raise PaperLedgerError("a position does not belong to the account")
    open_positions = tuple(
        position for position in positions if position.status is PaperPositionStatus.OPEN
    )
    closed_positions = tuple(
        position for position in positions if position.status is PaperPositionStatus.CLOSED
    )
    realized_values: list[Decimal] = []
    for position in closed_positions:
        assert position.realized_pnl is not None
        realized_values.append(position.realized_pnl)
    with localcontext(exact_context()):
        realized = sum(realized_values, Decimal(0))
    return PaperAccountSummary(
        account=account,
        open_positions=open_positions,
        closed_positions=closed_positions,
        realized_pnl=realized,
    )
