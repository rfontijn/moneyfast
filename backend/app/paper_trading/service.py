"""Persistent paper administration; the database is the only source of truth.

The service loads proposals, accounts and positions itself and never accepts a proposal or
portfolio snapshot from the caller. Every state change runs in one transaction that locks
the account row before the proposal row and position. It reads no clock and never places
real orders.
"""

from datetime import datetime
from decimal import Decimal, DecimalException, localcontext
from typing import Self
from uuid import UUID

from pydantic import TypeAdapter, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import FeeRates, Instrument, Ticker, TradingRules
from app.domain.market.values import DomainModel, UtcDatetime
from app.infrastructure.persistence.paper_repository import PaperRepository
from app.paper_trading import closing, engine
from app.paper_trading.calculations import exact_context
from app.paper_trading.closing import (
    PaperCloseRequest,
    PaperPositionStatus,
    validate_close_request,
)
from app.paper_trading.ledger import (
    PaperAccount,
    PaperAccountSummary,
    PaperLedgerError,
    PaperPosition,
    account_summary,
    portfolio_snapshot,
    position_from_proposal,
    validate_cash_invariant,
)
from app.paper_trading.models import PaperProposal, PaperProposalStatus, PaperTradingPolicy
from app.risk import RiskAssessmentInput, RiskLimits
from app.signals.models import Signal

_UTC_DATETIME = TypeAdapter(UtcDatetime)


class PaperServiceError(Exception):
    """Base class of paper administration errors."""


class PaperAccountNotFoundError(PaperServiceError):
    pass


class PaperProposalNotFoundError(PaperServiceError):
    pass


class PaperPositionNotFoundError(PaperServiceError):
    pass


class PaperConflictError(PaperServiceError):
    """An existing account or proposal differs from the request with the same identity."""


class PaperChronologyConflictError(ValueError):
    """The supplied server time precedes the locked account's last activity."""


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


class PaperCloseResult(DomainModel):
    position: PaperPosition | None
    reasons: tuple[str, ...]
    created: bool

    @model_validator(mode="after")
    def _validate_result(self) -> Self:
        if (self.position is None) != bool(self.reasons):
            raise ValueError("a result has a closed position or rejection reasons")
        if self.position is not None and self.position.status is not PaperPositionStatus.CLOSED:
            raise ValueError("a close result contains a closed position")
        if self.created and self.position is None:
            raise ValueError("a newly created close requires a closed position")
        return self


def _account_state(
    account: PaperAccount,
    *,
    cash: Decimal | None = None,
    last_activity_at: datetime | None = None,
) -> PaperAccount:
    return PaperAccount(
        quote_asset=account.quote_asset,
        initial_cash=account.initial_cash,
        cash=account.cash if cash is None else cash,
        opened_at=account.opened_at,
        last_activity_at=(
            account.last_activity_at if last_activity_at is None else last_activity_at
        ),
    )


_CLOSE_ID_CONSTRAINT = "uq_paper_positions_close_id"


def _is_close_id_violation(error: IntegrityError) -> bool:
    # The asyncpg dialect wraps the driver error, so the constraint name sits on
    # error.orig.orig (or __cause__) instead of directly on error.orig.
    pending: list[object] = [error.orig]
    seen: set[int] = set()
    while pending and len(seen) < 8:
        candidate = pending.pop()
        if candidate is None or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        diagnostic = getattr(candidate, "diag", None)
        if (
            getattr(candidate, "constraint_name", None) == _CLOSE_ID_CONSTRAINT
            or getattr(diagnostic, "constraint_name", None) == _CLOSE_ID_CONSTRAINT
        ):
            return True
        pending.append(getattr(candidate, "orig", None))
        pending.append(getattr(candidate, "__cause__", None))
    return False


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
    """Administers proposals and positions against a persistent paper account."""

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
            last_activity_at=opened_at,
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

    async def list_position_history(self, quote_asset: str) -> list[PaperPosition]:
        async with self._sessions() as session:
            return await PaperRepository(session).list_position_history(quote_asset)

    async def get_position(self, proposal_id: UUID) -> PaperPosition | None:
        async with self._sessions() as session:
            return await PaperRepository(session).get_position(proposal_id)

    async def get_account_summary(self, quote_asset: str) -> PaperAccountSummary | None:
        """Summarize the account; the account lock serializes the read against mutations."""
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            # Every mutation locks the account row first, so holding that row lock gives a
            # consistent account and position history within this transaction.
            account = await repository.get_account(quote_asset, lock=True)
            if account is None:
                return None
            positions = await repository.list_position_history(quote_asset)
            validate_cash_invariant(account, positions)
            return account_summary(account, positions)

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
            if market.evaluated_at < account.last_activity_at:
                raise PaperChronologyConflictError(
                    "proposal time must not precede the last account activity"
                )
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
            await repository.set_activity(
                _account_state(account, last_activity_at=market.evaluated_at)
            )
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
            if market.evaluated_at < account.last_activity_at:
                raise PaperChronologyConflictError(
                    "approval time must not precede the last account activity"
                )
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
                    _account_state(account, cash=cash, last_activity_at=market.evaluated_at)
                )
            else:
                await repository.set_activity(
                    _account_state(account, last_activity_at=market.evaluated_at)
                )
            return approved

    async def cancel_proposal(self, proposal_id: UUID, cancelled_at: datetime) -> PaperProposal:
        """Cancel a pending proposal; a proposal that is no longer pending is unchanged."""
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            account, proposal = await self._lock(repository, proposal_id)
            if proposal.status is not PaperProposalStatus.PENDING:
                return proposal
            cancelled_at = _UTC_DATETIME.validate_python(cancelled_at, strict=True)
            if cancelled_at < account.last_activity_at:
                raise PaperChronologyConflictError(
                    "cancellation time must not precede the last account activity"
                )
            positions = await repository.list_position_history(account.quote_asset)
            validate_cash_invariant(account, positions)
            cancelled = engine.cancel_proposal(proposal, proposal_id, cancelled_at)
            await repository.finalize_proposal(cancelled)
            await repository.set_activity(_account_state(account, last_activity_at=cancelled_at))
            return cancelled

    async def close_position(
        self, proposal_id: UUID, request: PaperCloseRequest
    ) -> PaperCloseResult:
        """Close a stored position with one idempotent, atomic paper SELL."""
        async with self._sessions() as session, session.begin():
            repository = PaperRepository(session)
            account, proposal, position = await self._lock_for_close(repository, proposal_id)
            if position.status is PaperPositionStatus.CLOSED:
                if position.close_id == request.close_id and position.close_request == request:
                    return PaperCloseResult(position=position, reasons=(), created=False)
                raise PaperConflictError("the position was already closed differently")
            existing_position_id = await repository.position_for_close_id(request.close_id)
            if existing_position_id is not None and existing_position_id != proposal_id:
                raise PaperConflictError("close_id already belongs to another position")

            validate_close_request(position, request, account.last_activity_at)
            positions = await repository.list_position_history(account.quote_asset)
            validate_cash_invariant(account, positions)
            last_observed = await repository.last_close_observation(
                position.quote_asset, position.instrument_id, position.source
            )
            outcome = closing.close_position(
                position, request, last_observed, account.last_activity_at
            )
            if outcome.position is None:
                return PaperCloseResult(position=None, reasons=outcome.reasons, created=False)
            closed = outcome.position
            try:
                async with session.begin_nested():
                    await repository.close_position(closed)
            except IntegrityError as exc:
                if not _is_close_id_violation(exc):
                    raise
                raise PaperConflictError("close_id already belongs to another position") from exc

            assert closed.net_proceeds is not None
            try:
                with localcontext(exact_context()):
                    cash = account.cash + closed.net_proceeds
            except DecimalException as exc:
                raise PaperLedgerError("paper cash arithmetic is not supported") from exc
            await repository.set_cash(
                _account_state(
                    account,
                    cash=cash,
                    last_activity_at=request.evaluated_at,
                )
            )
            return PaperCloseResult(position=closed, reasons=(), created=True)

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

    async def _lock_for_close(
        self, repository: PaperRepository, proposal_id: UUID
    ) -> tuple[PaperAccount, PaperProposal, PaperPosition]:
        quote_asset = await repository.proposal_quote_asset(proposal_id)
        if quote_asset is None:
            raise PaperPositionNotFoundError(f"no position exists for proposal {proposal_id}")
        account = await self._lock_account(repository, quote_asset)
        proposal = await repository.get_proposal(proposal_id, lock=True)
        if proposal is None:
            raise PaperPositionNotFoundError(f"no position exists for proposal {proposal_id}")
        if proposal.status is not PaperProposalStatus.FILLED:
            raise PaperPositionNotFoundError(
                f"no filled position exists for proposal {proposal_id}"
            )
        position = await repository.get_position(proposal_id, lock=True)
        if position is None:
            raise PaperPositionNotFoundError(f"no position exists for proposal {proposal_id}")
        return account, proposal, position

    async def _input(
        self, repository: PaperRepository, account: PaperAccount, market: PaperMarketSnapshot
    ) -> RiskAssessmentInput:
        positions = await repository.list_position_history(account.quote_asset)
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
