"""Persistent paper administration; the database is the only source of truth.

The service loads proposals, accounts and positions itself and never accepts a proposal or
portfolio snapshot from the caller. Every state change runs in one transaction that locks
the account row before the proposal row. It reads no clock and never places real orders.
"""

from datetime import datetime
from decimal import Decimal, localcontext
from typing import Self
from uuid import UUID

from pydantic import model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import FeeRates, Instrument, Ticker, TradingRules
from app.domain.market.values import DomainModel, UtcDatetime
from app.infrastructure.persistence.paper_repository import PaperRepository
from app.paper_trading import engine
from app.paper_trading.calculations import exact_context
from app.paper_trading.ledger import (
    PaperAccount,
    PaperLedgerError,
    PaperPosition,
    portfolio_snapshot,
    position_from_proposal,
)
from app.paper_trading.models import PaperProposal, PaperProposalStatus, PaperTradingPolicy
from app.risk import RiskAssessmentInput, RiskLimits
from app.signals.models import Signal


class PaperServiceError(Exception):
    """Base class of paper administration errors."""


class PaperAccountNotFoundError(PaperServiceError):
    pass


class PaperProposalNotFoundError(PaperServiceError):
    pass


class PaperConflictError(PaperServiceError):
    """An existing account or proposal differs from the request with the same identity."""


class PaperMarketSnapshot(DomainModel):
    """Caller-supplied market observations; the portfolio always comes from the database."""

    signal: Signal
    instrument: Instrument
    ticker: Ticker
    trading_rules: TradingRules
    fee_rates: FeeRates
    evaluated_at: UtcDatetime


class PaperCreationResult(DomainModel):
    """A stored proposal, or rejection reasons when nothing was stored."""

    proposal: PaperProposal | None
    reasons: tuple[str, ...]
    created: bool

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if (self.proposal is None) != bool(self.reasons):
            raise ValueError("a result has either a proposal or rejection reasons")
        if self.created and (
            self.proposal is None or self.proposal.status is not PaperProposalStatus.PENDING
        ):
            raise ValueError("a newly created proposal is pending")
        return self


def _market_of(data: RiskAssessmentInput) -> PaperMarketSnapshot:
    return PaperMarketSnapshot(
        signal=data.signal,
        instrument=data.instrument,
        ticker=data.ticker,
        trading_rules=data.trading_rules,
        fee_rates=data.fee_rates,
        evaluated_at=data.evaluated_at,
    )


def _same_request(
    proposal: PaperProposal,
    market: PaperMarketSnapshot,
    limits: RiskLimits,
    policy: PaperTradingPolicy,
) -> bool:
    return (
        _market_of(proposal.initial_input) == market
        and proposal.risk_limits == limits
        and proposal.policy == policy
    )


class PaperTradingService:
    """Creates, approves and cancels paper proposals against a persistent paper account."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def open_account(
        self, quote_asset: str, initial_cash: Decimal, opened_at: datetime
    ) -> PaperAccount:
        """Open an account; the same request again returns the current account state."""
        requested = PaperAccount(
            quote_asset=quote_asset,
            initial_cash=initial_cash,
            cash=initial_cash,
            opened_at=opened_at,
        )
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            if await repository.add_account(requested):
                return requested
            existing = await repository.get_account(requested.quote_asset)
            if existing is None:
                raise PaperLedgerError("paper account disappeared during opening")
            if (
                existing.initial_cash != requested.initial_cash
                or existing.opened_at != requested.opened_at
            ):
                raise PaperConflictError("a different paper account exists for this quote asset")
            return existing

    async def get_account(self, quote_asset: str) -> PaperAccount | None:
        async with self._sessions() as session:
            return await PaperRepository(session).get_account(quote_asset)

    async def get_proposal(self, proposal_id: UUID) -> PaperProposal | None:
        async with self._sessions() as session:
            return await PaperRepository(session).get_proposal(proposal_id)

    async def list_positions(self, quote_asset: str) -> list[PaperPosition]:
        async with self._sessions() as session:
            return await PaperRepository(session).list_positions(quote_asset)

    async def create_proposal(
        self,
        proposal_id: UUID,
        market: PaperMarketSnapshot,
        limits: RiskLimits,
        policy: PaperTradingPolicy,
    ) -> PaperCreationResult:
        """Assess against the stored account and store an eligible pending proposal.

        An existing ``proposal_id`` with the same request returns the stored proposal in its
        current state; a different request raises ``PaperConflictError``. A rejected
        creation stores nothing.
        """
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            account = await self._lock_account(repository, market.instrument.quote_asset)
            existing = await repository.get_proposal(proposal_id, lock=True)
            if existing is not None:
                if not _same_request(existing, market, limits, policy):
                    raise PaperConflictError("a different proposal exists with this id")
                return PaperCreationResult(proposal=existing, reasons=(), created=False)
            data = await self._input(repository, account, market)
            result = engine.create_proposal(proposal_id, data, limits, policy)
            if result.proposal is None:
                return PaperCreationResult(proposal=None, reasons=result.reasons, created=False)
            if not await repository.add_proposal(result.proposal):
                existing = await repository.get_proposal(proposal_id, lock=True)
                if existing is None:
                    raise PaperLedgerError("proposal disappeared after a conflicting insert")
                if not _same_request(existing, market, limits, policy):
                    raise PaperConflictError("a different proposal exists with this id")
                return PaperCreationResult(proposal=existing, reasons=(), created=False)
            return PaperCreationResult(proposal=result.proposal, reasons=(), created=True)

    async def approve_proposal(
        self, proposal_id: UUID, market: PaperMarketSnapshot
    ) -> PaperProposal:
        """Explicitly approve with a fresh assessment against the stored account.

        A filled approval stores the fill, opens the position and debits cash in the same
        transaction. A proposal that is no longer pending is returned unchanged.
        """
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            account, proposal = await self._lock(repository, proposal_id)
            if proposal.status is not PaperProposalStatus.PENDING:
                return proposal
            data = await self._input(repository, account, market)
            approved = engine.approve_proposal(proposal, proposal_id, data)
            await repository.finalize_proposal(approved)
            if approved.status is PaperProposalStatus.FILLED:
                position = position_from_proposal(approved)
                with localcontext(exact_context()):
                    cash = account.cash - position.total_cost
                if cash < 0:
                    raise PaperLedgerError("a fill must not exceed the paper cash")
                await repository.add_position(position)
                await repository.set_cash(
                    PaperAccount(
                        quote_asset=account.quote_asset,
                        initial_cash=account.initial_cash,
                        cash=cash,
                        opened_at=account.opened_at,
                    )
                )
            return approved

    async def cancel_proposal(self, proposal_id: UUID, cancelled_at: datetime) -> PaperProposal:
        """Cancel a pending proposal; a proposal that is no longer pending is unchanged."""
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            _, proposal = await self._lock(repository, proposal_id)
            if proposal.status is not PaperProposalStatus.PENDING:
                return proposal
            cancelled = engine.cancel_proposal(proposal, proposal_id, cancelled_at)
            await repository.finalize_proposal(cancelled)
            return cancelled

    async def _lock_account(self, repository: PaperRepository, quote_asset: str) -> PaperAccount:
        account = await repository.get_account(quote_asset, lock=True)
        if account is None:
            raise PaperAccountNotFoundError(f"no paper account exists for {quote_asset}")
        return account

    async def _lock(
        self, repository: PaperRepository, proposal_id: UUID
    ) -> tuple[PaperAccount, PaperProposal]:
        # The quote asset of a proposal never changes, so it is read before taking the locks
        # in the fixed order account, then proposal.
        quote_asset = await repository.proposal_quote_asset(proposal_id)
        if quote_asset is None:
            raise PaperProposalNotFoundError(f"no paper proposal exists with id {proposal_id}")
        account = await self._lock_account(repository, quote_asset)
        proposal = await repository.get_proposal(proposal_id, lock=True)
        if proposal is None:
            raise PaperProposalNotFoundError(f"no paper proposal exists with id {proposal_id}")
        return account, proposal

    async def _input(
        self, repository: PaperRepository, account: PaperAccount, market: PaperMarketSnapshot
    ) -> RiskAssessmentInput:
        positions = await repository.list_positions(account.quote_asset)
        return RiskAssessmentInput(
            signal=market.signal,
            instrument=market.instrument,
            ticker=market.ticker,
            trading_rules=market.trading_rules,
            fee_rates=market.fee_rates,
            portfolio=portfolio_snapshot(
                account, positions, market.instrument.id, market.evaluated_at
            ),
            evaluated_at=market.evaluated_at,
        )
