"""Live operator commands (TASK-025E1). Server-owned inputs; only the ledger mutates state.

Proposals are derived from a stored signal, current market observations and ledger figures.
An approval is explicit, per trade and short-lived, and is bound to the stored proposal and a
fresh risk assessment before the execution service may place anything. Disabling never
cancels or sells; it only stops new entries.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from app.domain.market.values import DomainModel, UtcDatetime
from app.live_trading.execution import (
    LiveExecutionService,
    LiveSubmissionClosedError,
    MarketTermsProvider,
    Submission,
)
from app.live_trading.limits import (
    LIVE_CAP_EUR,
    MARKET_TERMS_MAX_AGE,
    PROPOSAL_MAX_AGE,
    PROTECTION_MAX_WINDOW,
)
from app.live_trading.models import (
    EntryOrderSpec,
    LiveAllocationPolicy,
    LiveApproval,
    LiveMarketTerms,
    LivePortfolio,
    LiveTradingState,
    PositionOverview,
    ReconciliationIncident,
    TradingStatus,
)
from app.live_trading.proposals import (
    LiveProposal,
    LiveProposalStatus,
    build_terms,
    proposal_hash,
)
from app.live_trading.rules import ZERO
from app.live_trading.service import (
    LiveLedgerError,
    LiveProposalConflictError,
    LiveProposalNotFoundError,
)
from app.market_data.trading_rules import TradingRulesProvider
from app.paper_trading.gateway import StoredSignalNotFoundError, observe_market
from app.paper_trading.inputs import (
    AccountFeesProvider,
    PaperInputStore,
    QuoteProvider,
    ServerClock,
    SignalKey,
)
from app.risk.binding import risk_binding_hash
from app.risk.engine import RiskEngine
from app.risk.models import PortfolioRiskSnapshot, RiskAssessmentInput
from app.signals.models import Signal

_UTC: TypeAdapter[datetime] = TypeAdapter(UtcDatetime)
logger = logging.getLogger(__name__)

# The approve request submits at once; the approval only has to outlive that request.
APPROVAL_VALIDITY: Final = timedelta(seconds=30)
# The most rows one operator overview returns; the newest come first.
OVERVIEW_LIMIT: Final = 100


class LiveInputsUnavailableError(Exception):
    """No trustworthy observation is available; nothing was decided or stored."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LiveProposalStateError(Exception):
    """The proposal cannot be approved in its current state."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class OperatorLedger(Protocol):
    """The ledger operations the operator workflow uses; ``LiveTradingLedger`` has them."""

    async def state(self) -> LiveTradingState: ...

    async def allocation_policy(self) -> LiveAllocationPolicy | None: ...

    async def set_allocation_policy(self, policy: LiveAllocationPolicy) -> None: ...

    async def set_state(self, status: TradingStatus) -> LiveTradingState: ...

    async def portfolio(self, market: str, now: datetime) -> LivePortfolio: ...

    async def create_proposal(self, proposal: LiveProposal) -> tuple[LiveProposal, bool]: ...

    async def proposal(self, proposal_id: UUID) -> LiveProposal | None: ...

    async def cancel_proposal(self, proposal_id: UUID, now: datetime) -> LiveProposal: ...

    async def proposals(self, *, pending_only: bool, limit: int) -> list[LiveProposal]: ...

    async def positions(self, *, open_only: bool, limit: int) -> list[PositionOverview]: ...

    async def incidents(self, *, open_only: bool) -> list[ReconciliationIncident]: ...

    async def resolve_incident(self, incident_id: UUID, reason: str, now: datetime) -> None: ...

    async def release_unknown(self, order_id: UUID, reason: str, now: datetime) -> None: ...


class LiveCreationResult(DomainModel):
    """A stored proposal, or the reasons why nothing was stored."""

    proposal: LiveProposal | None
    reasons: tuple[str, ...]
    created: bool


class LiveApprovalResult(DomainModel):
    proposal: LiveProposal
    submission: Submission


class LiveStatus(DomainModel):
    state: LiveTradingState
    cap_quote: Decimal | None
    # Whether the code gate and the configuration allow order submission at all.
    submission_open: bool


class LiveGateway:
    def __init__(
        self,
        *,
        ledger: OperatorLedger,
        execution: LiveExecutionService,
        store: PaperInputStore,
        quotes: QuoteProvider,
        fees: AccountFeesProvider,
        rules: TradingRulesProvider,
        market_terms: MarketTermsProvider,
        risk_engine: RiskEngine,
        approved_by: str,
        operator_id: int,
        source: str,
        markets: Sequence[str],
        timeout_seconds: float,
        clock: ServerClock,
        closers: Sequence[Callable[[], Awaitable[None]]] = (),
        on_submission: Callable[[], None] | None = None,
    ) -> None:
        self._ledger = ledger
        self._execution = execution
        self._store = store
        self._quotes = quotes
        self._fees = fees
        self._rules = rules
        self._market_terms = market_terms
        self._risk = risk_engine
        self._approved_by = approved_by
        self._operator_id = operator_id
        self._source = source
        self._markets = frozenset(markets)
        self._timeout = timeout_seconds
        self._clock = clock
        self._closers = tuple(closers)
        self._on_submission = on_submission

    def now(self) -> datetime:
        """The server clock, as a validated UTC time."""
        return _UTC.validate_python(self._clock(), strict=True)

    async def aclose(self) -> None:
        for close in self._closers:
            await close()

    async def create(self, proposal_id: UUID, key: SignalKey) -> LiveCreationResult:
        existing = await self._ledger.proposal(proposal_id)
        if existing is not None:
            if existing.signal_key != key:
                raise LiveProposalConflictError("proposal ID belongs to another signal")
            return LiveCreationResult(proposal=existing, reasons=(), created=False)
        signal = await self._store.get_signal(key)
        if signal is None:
            raise StoredSignalNotFoundError
        if SignalKey.of(signal) != key:
            raise LiveInputsUnavailableError("stored_signal_binding")
        # Refuse a market outside the configured live markets before any exchange read.
        instrument = await self._store.get_instrument(signal.instrument_id)
        if (
            instrument is None
            or f"{instrument.base_asset}-{instrument.quote_asset}" not in self._markets
        ):
            return LiveCreationResult(proposal=None, reasons=("market_not_enabled",), created=False)
        data, portfolio = await self._risk_input(signal)
        market = _market(data)
        market_terms = await self._terms(market)
        assessment = self._risk.assess(data)
        terms = build_terms(data, assessment, market_terms, portfolio.available_quote)
        if isinstance(terms, tuple):
            return LiveCreationResult(proposal=None, reasons=terms, created=False)
        now = self.now()
        binding = risk_binding_hash(data, assessment)
        proposal = LiveProposal(
            id=proposal_id,
            proposal_hash=proposal_hash(proposal_id, key, terms, binding, now),
            signal_key=key,
            terms=terms,
            risk_binding_hash=binding,
            risk_evaluated_at=data.evaluated_at,
            assessment=assessment,
            status=LiveProposalStatus.PENDING,
            created_at=now,
            expires_at=now + PROPOSAL_MAX_AGE,
            updated_at=now,
        )
        stored, created = await self._ledger.create_proposal(proposal)
        return LiveCreationResult(proposal=stored, reasons=(), created=created)

    async def get(self, proposal_id: UUID) -> LiveProposal:
        proposal = await self._ledger.proposal(proposal_id)
        if proposal is None:
            raise LiveProposalNotFoundError("live proposal not found")
        return proposal

    async def approve(self, proposal_id: UUID) -> LiveApprovalResult:
        """Approve one stored proposal and submit its single FOK entry, exactly once."""
        # A closed gate refuses before any market read or ledger change.
        self._execution.require_open()
        proposal = await self.get(proposal_id)
        if proposal.status is not LiveProposalStatus.PENDING:
            raise LiveProposalStateError("proposal_not_pending")
        if not self.now() < proposal.expires_at:
            raise LiveProposalStateError("proposal_expired")
        if proposal.terms.market not in self._markets:
            raise LiveProposalStateError("market_not_enabled")
        signal = await self._store.get_signal(proposal.signal_key)
        if signal is None:
            raise StoredSignalNotFoundError
        data, _ = await self._risk_input(signal)
        terms = proposal.terms
        if _market(data) != terms.market:
            raise LiveInputsUnavailableError("market_changed")
        now = self.now()
        approval = LiveApproval(
            proposal_hash=proposal.proposal_hash,
            approved_by=self._approved_by,
            operator_id=self._operator_id,
            market=terms.market,
            amount=terms.amount,
            max_limit_price=terms.limit_price,
            max_total_cost=terms.max_total_cost,
            stop_trigger=terms.stop_trigger,
            trigger_reference=terms.trigger_reference,
            take_profit=terms.take_profit,
            risk_binding_hash=proposal.risk_binding_hash,
            risk_evaluated_at=proposal.risk_evaluated_at,
            max_protect_base=terms.amount,
            protection_deadline=now + PROTECTION_MAX_WINDOW,
            expires_at=now + APPROVAL_VALIDITY,
            approved_at=now,
        )
        spec = EntryOrderSpec(
            id=uuid4(),
            client_order_id=uuid4(),
            market=terms.market,
            amount=terms.amount,
            limit_price=terms.limit_price,
            max_taker_fee_rate=terms.max_taker_fee_rate,
        )
        submission = await self._execution.submit_entry(
            approval, spec, data, proposal_id=proposal.id
        )
        if self._on_submission is not None:
            # Let the worker confirm the outcome through Get order without waiting a poll.
            self._on_submission()
        return LiveApprovalResult(proposal=await self.get(proposal_id), submission=submission)

    async def cancel(self, proposal_id: UUID) -> LiveProposal:
        return await self._ledger.cancel_proposal(proposal_id, self.now())

    async def status(self) -> LiveStatus:
        policy = await self._ledger.allocation_policy()
        try:
            self._execution.require_open()
            submission_open = True
        except LiveSubmissionClosedError:
            submission_open = False
        return LiveStatus(
            state=await self._ledger.state(),
            cap_quote=None if policy is None else policy.cap_quote,
            submission_open=submission_open,
        )

    async def arm(self) -> LiveTradingState:
        """Arm new entries. The first arm stores the fixed live cap as allocation policy."""
        policy = await self._ledger.allocation_policy()
        if policy is None:
            await self._ledger.set_allocation_policy(LiveAllocationPolicy(cap_quote=LIVE_CAP_EUR))
        elif policy.cap_quote != LIVE_CAP_EUR:
            raise LiveLedgerError("the allocation policy is not the fixed live cap")
        return await self._ledger.set_state(TradingStatus.ARMED)

    async def disable(self) -> LiveTradingState:
        """Emergency stop: no new entries. Never cancels, sells or removes protection."""
        return await self._ledger.set_state(TradingStatus.DISABLED)

    async def proposals(self, *, pending_only: bool) -> list[LiveProposal]:
        """Read only: the newest proposals, for the operator overview."""
        return await self._ledger.proposals(pending_only=pending_only, limit=OVERVIEW_LIMIT)

    async def positions(self, *, open_only: bool) -> list[PositionOverview]:
        """Read only: the newest positions with their single protective stop."""
        return await self._ledger.positions(open_only=open_only, limit=OVERVIEW_LIMIT)

    async def incidents(self, *, open_only: bool) -> list[ReconciliationIncident]:
        return await self._ledger.incidents(open_only=open_only)

    async def resolve_incident(self, incident_id: UUID, reason: str) -> None:
        await self._ledger.resolve_incident(incident_id, reason, self.now())

    async def release_unknown(self, order_id: UUID, reason: str) -> None:
        await self._ledger.release_unknown(order_id, reason, self.now())

    async def _risk_input(self, signal: Signal) -> tuple[RiskAssessmentInput, LivePortfolio]:
        snapshot = await observe_market(
            signal,
            store=self._store,
            quotes=self._quotes,
            fees=self._fees,
            rules=self._rules,
            source=self._source,
            timeout_seconds=self._timeout,
            clock=self._clock,
        )
        instrument = snapshot.instrument
        market = f"{instrument.base_asset}-{instrument.quote_asset}"
        portfolio = await self._ledger.portfolio(market, snapshot.evaluated_at)
        if portfolio.cap_quote != LIVE_CAP_EUR or instrument.quote_asset != "EUR":
            raise LiveInputsUnavailableError("allocation_policy")
        cap = portfolio.cap_quote
        data = RiskAssessmentInput(
            signal=snapshot.signal,
            instrument=instrument,
            ticker=snapshot.ticker,
            trading_rules=snapshot.trading_rules,
            fee_rates=snapshot.fee_rates,
            portfolio=PortfolioRiskSnapshot(
                quote_asset=instrument.quote_asset,
                # The live cap is the whole equity ScalpAI may use; profits never raise it.
                equity=cap,
                day_start_equity=cap,
                available_quote_balance=max(ZERO, portfolio.available_quote),
                daily_loss=portfolio.daily_loss,
                open_positions=portfolio.open_positions,
                instrument_exposure=portfolio.instrument_exposure,
            ),
            evaluated_at=snapshot.evaluated_at,
        )
        return data, portfolio

    async def _terms(self, market: str) -> LiveMarketTerms:
        try:
            terms = await self._market_terms.market_terms(market)
        except Exception as exc:
            logger.warning(
                "Live market terms unavailable",
                extra={"event": "live.market_terms_unavailable", "error_type": type(exc).__name__},
            )
            raise LiveInputsUnavailableError("market_terms_unavailable") from None
        age = self.now() - terms.observed_at
        if terms.market != market or age < timedelta(0) or age > MARKET_TERMS_MAX_AGE:
            raise LiveInputsUnavailableError("market_terms_stale")
        return terms


def _market(data: RiskAssessmentInput) -> str:
    return f"{data.instrument.base_asset}-{data.instrument.quote_asset}"
