"""Live order execution workflow (TASK-025D1). Closed by default and not wired to any runtime.

The workflow places at most one FOK limit entry per approval and at most one protective stop
per entry, each through one writer call that is never repeated. Before every write the order
is persisted as ``submitting``. Any outcome other than an accepted order or a definitive
rejection is unknown: it opens an incident, blocks trading and keeps the reservation. There is
no retry, no second stop, no take-profit order and no automatic sell (TASK-025D0).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from app.domain.market.values import DomainModel, UtcDatetime
from app.live_trading import limits
from app.live_trading.exchange import (
    EntryPlacement,
    ExchangeOrderWriter,
    StopPlacement,
    SubmitOutcome,
    SubmitResult,
)
from app.live_trading.models import (
    EntryOrderSpec,
    LiveAllocationPolicy,
    LiveApproval,
    LiveMarketTerms,
    LiveOperatorId,
    LiveOrder,
    OrderRole,
    OrderStatus,
    ProtectionView,
)
from app.live_trading.reconciliation import ReconciliationReport
from app.live_trading.rules import entry_term_problems, stop_term_problems
from app.risk.binding import risk_binding_hash
from app.risk.engine import RiskEngine
from app.risk.models import RiskAssessmentInput, RiskAssessmentStatus

_UTC: TypeAdapter[datetime] = TypeAdapter(UtcDatetime)
logger = logging.getLogger(__name__)


class LiveExecutionError(ValueError):
    """The execution gate or the submission preconditions refuse the request. No write."""


class LiveSubmissionClosedError(LiveExecutionError):
    """The code gate or the live configuration keeps order submission closed. No write."""


class LiveExecutionConfig(DomainModel):
    """Explicit live configuration. Disabled unless set otherwise."""

    enabled: bool = False
    # The ScalpAI Bitvavo operatorId; every approval must carry exactly this value.
    operator_id: LiveOperatorId


class ExecutionLedger(Protocol):
    """The ledger operations the workflow uses; ``LiveTradingLedger`` provides them."""

    async def allocation_policy(self) -> LiveAllocationPolicy | None: ...

    async def reserve_entry(
        self,
        approval: LiveApproval,
        order_spec: EntryOrderSpec,
        now: datetime,
        *,
        risk_hash: str | None = None,
        required_cap: Decimal | None = None,
        proposal_id: UUID | None = None,
    ) -> LiveOrder: ...

    async def protection_view(self, entry_id: UUID) -> ProtectionView | None: ...

    async def register_protective_stop(self, order: LiveOrder, now: datetime) -> None: ...

    async def mark_submitting(self, order_id: UUID, now: datetime) -> None: ...

    async def mark_unknown(self, order_id: UUID, now: datetime) -> None: ...

    async def mark_rejected(self, order_id: UUID, now: datetime) -> None: ...

    async def recover_submitting(self, now: datetime) -> list[UUID]: ...


class MarketTermsProvider(Protocol):
    async def market_terms(self, market: str) -> LiveMarketTerms:
        """Read the current exchange rules of one market. Raise when they are unavailable."""
        ...


class ReconciliationCycle(Protocol):
    async def run_cycle(self) -> ReconciliationReport: ...


class SubmissionOutcome(StrEnum):
    # The exchange returned an order identity; the Get order reconciler confirms the rest.
    SUBMITTED = "submitted"
    # Definitively rejected under the proven contract; the order is terminal.
    REJECTED = "rejected"
    # The outcome is not known: incident, blocked state and held reservation.
    UNKNOWN = "unknown"
    # The position is not yet confirmed and settled; nothing was sent. Try again later.
    NOT_READY = "not_ready"
    # The stop cannot cover the position exactly or in time; nothing was sent. Alarm.
    NOT_PROTECTABLE = "not_protectable"


class Submission(DomainModel):
    outcome: SubmissionOutcome
    order_id: UUID | None = None
    problems: tuple[str, ...] = ()


class LiveExecutionService:
    def __init__(
        self,
        ledger: ExecutionLedger,
        writer: ExchangeOrderWriter,
        market_terms: MarketTermsProvider,
        risk_engine: RiskEngine,
        clock: Callable[[], datetime],
        *,
        config: LiveExecutionConfig,
        reconciler: ReconciliationCycle | None = None,
    ) -> None:
        self._ledger = ledger
        self._writer = writer
        self._market_terms = market_terms
        self._risk = risk_engine
        self._clock = clock
        self._config = config
        self._reconciler = reconciler

    def _now(self) -> datetime:
        return _UTC.validate_python(self._clock(), strict=True)

    def require_open(self) -> None:
        """Raise ``LiveSubmissionClosedError`` unless order submission may happen at all."""
        # Read at call time: only a reviewed code change can open the gate.
        if not limits.LIVE_ORDER_SUBMISSION_VERIFIED:
            raise LiveSubmissionClosedError("live order submission is not verified")
        if not self._config.enabled:
            raise LiveSubmissionClosedError("live execution is not enabled")

    async def recover(self) -> list[UUID]:
        """Startup recovery: every order left in ``submitting`` becomes unknown (B-08)."""
        return await self._ledger.recover_submitting(self._now())

    async def submit_entry(
        self,
        approval: LiveApproval,
        spec: EntryOrderSpec,
        risk_input: RiskAssessmentInput,
        *,
        proposal_id: UUID | None = None,
    ) -> Submission:
        """Place the single FOK limit entry of one approval, exactly once.

        With ``proposal_id`` the ledger also binds the approval to that stored proposal.
        """
        self.require_open()
        now = self._now()
        if approval.operator_id != self._config.operator_id:
            raise LiveExecutionError("approval operatorId differs from the live configuration")
        if not approval.approved_at <= now < approval.expires_at:
            raise LiveExecutionError("approval is not valid now")
        policy = await self._ledger.allocation_policy()
        if policy is None or policy.cap_quote != limits.LIVE_CAP_EUR:
            raise LiveExecutionError("live allocation policy is not the required cap")
        terms = await self._terms(spec.market, now)
        problems = entry_term_problems(approval, spec, terms)
        if problems:
            raise LiveExecutionError("entry cannot be placed exactly: " + ", ".join(problems))
        risk_hash = self._assess(approval, spec, risk_input, now)

        order = await self._ledger.reserve_entry(
            approval,
            spec,
            now,
            risk_hash=risk_hash,
            required_cap=limits.LIVE_CAP_EUR,
            proposal_id=proposal_id,
        )
        await self._ledger.mark_submitting(order.id, self._now())
        placement = EntryPlacement(
            market=order.market,
            client_order_id=order.client_order_id,
            operator_id=approval.operator_id,
            amount=order.amount,
            limit_price=spec.limit_price,
        )
        return await self._send(order.id, lambda: self._writer.place_fok_entry(placement))

    async def protect_entry(self, entry_id: UUID) -> Submission:
        """Place the single protective stop for the confirmed net position, exactly once.

        Allowed while trading is blocked, also after a partially filled FOK entry. It never
        resolves an incident and never unblocks entries (B-14).
        """
        self.require_open()
        view = await self._ledger.protection_view(entry_id)
        if view is None:
            raise LiveExecutionError("entry not found")
        approval = view.approval
        if approval.operator_id != self._config.operator_id:
            raise LiveExecutionError("approval operatorId differs from the live configuration")
        if view.has_stop:
            raise LiveExecutionError("the entry already has its single protective stop")
        now = self._now()
        if not now < approval.protection_deadline:
            return self._alarm(entry_id, ("protection_deadline_passed",))
        entry = view.entry
        if (
            view.net_base is None
            or not view.fills_settled
            or entry.totals_pending
            or entry.status not in {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED}
        ):
            return Submission(outcome=SubmissionOutcome.NOT_READY, order_id=entry_id)
        terms = await self._terms(entry.market, now)
        problems = stop_term_problems(view.net_base, approval, terms)
        if problems:
            return self._alarm(entry_id, problems)

        stop = LiveOrder(
            id=uuid4(),
            client_order_id=uuid4(),
            market=entry.market,
            role=OrderRole.PROTECTIVE_STOP,
            side="sell",
            order_type="stop_loss",
            amount=view.net_base,
            trigger_price=approval.stop_trigger,
            trigger_reference=approval.trigger_reference,
            entry_id=entry.id,
            status=OrderStatus.PREPARED,
            created_at=now,
            updated_at=now,
        )
        await self._ledger.register_protective_stop(stop, now)
        await self._ledger.mark_submitting(stop.id, self._now())
        placement = StopPlacement(
            market=stop.market,
            client_order_id=stop.client_order_id,
            operator_id=approval.operator_id,
            amount=stop.amount,
            trigger_price=approval.stop_trigger,
            trigger_reference=approval.trigger_reference,
        )
        return await self._send(stop.id, lambda: self._writer.place_protective_stop(placement))

    async def _terms(self, market: str, now: datetime) -> LiveMarketTerms:
        terms = await self._market_terms.market_terms(market)
        age = now - terms.observed_at
        if terms.market != market or age.total_seconds() < 0 or age > limits.MARKET_TERMS_MAX_AGE:
            raise LiveExecutionError("market terms are not current for this market")
        return terms

    def _assess(
        self,
        approval: LiveApproval,
        spec: EntryOrderSpec,
        data: RiskAssessmentInput,
        now: datetime,
    ) -> str:
        """Run a fresh risk assessment and bind it to the approved terms (B-13)."""
        age = now - data.evaluated_at
        if age.total_seconds() < 0 or age > limits.RISK_MAX_AGE:
            raise LiveExecutionError("risk input is not fresh")
        if f"{data.instrument.base_asset}-{data.instrument.quote_asset}" != spec.market:
            raise LiveExecutionError("risk input is for another market")
        # A stop at or above the assessed stop never risks more than was assessed.
        if approval.stop_trigger < data.signal.stop_loss:
            raise LiveExecutionError("approved stop is below the assessed stop")
        assessment = self._risk.assess(data)
        if (
            assessment.status is not RiskAssessmentStatus.ELIGIBLE
            or assessment.quantity is None
            or assessment.estimated_entry_fill is None
        ):
            raise LiveExecutionError("risk assessment is not eligible")
        if spec.amount > assessment.quantity:
            raise LiveExecutionError("entry amount exceeds the assessed quantity")
        if assessment.estimated_entry_fill > approval.max_limit_price:
            raise LiveExecutionError("assessed entry fill exceeds the approved limit")
        return risk_binding_hash(data, assessment)

    async def _send(
        self, order_id: UUID, send: Callable[[], Awaitable[SubmitResult]]
    ) -> Submission:
        """One writer call. Only an accepted order or a definitive rejection is not unknown."""
        try:
            result = await send()
        except asyncio.CancelledError:
            # The request may already have reached the exchange.
            await self._ledger.mark_unknown(order_id, self._now())
            raise
        except Exception:
            logger.exception("live order submission failed", extra={"order_id": str(order_id)})
            await self._ledger.mark_unknown(order_id, self._now())
            return Submission(outcome=SubmissionOutcome.UNKNOWN, order_id=order_id)
        if result.outcome == SubmitOutcome.ACCEPTED:
            await self._confirm()
            return Submission(outcome=SubmissionOutcome.SUBMITTED, order_id=order_id)
        if result.definitively_rejected:
            await self._ledger.mark_rejected(order_id, self._now())
            return Submission(outcome=SubmissionOutcome.REJECTED, order_id=order_id)
        await self._ledger.mark_unknown(order_id, self._now())
        return Submission(outcome=SubmissionOutcome.UNKNOWN, order_id=order_id)

    async def _confirm(self) -> None:
        """Ask the Get order reconciler to link and confirm; never decides anything here."""
        if self._reconciler is None:
            return
        try:
            await self._reconciler.run_cycle()
        except Exception:
            logger.exception("live reconciliation after submission failed")

    @staticmethod
    def _alarm(entry_id: UUID, problems: tuple[str, ...]) -> Submission:
        # The position stays visible with its protection incident; an operator decides.
        logger.error(
            "LIVE ALARM: position cannot be protected; manual review required",
            extra={"entry_id": str(entry_id), "problems": ",".join(problems)},
        )
        return Submission(
            outcome=SubmissionOutcome.NOT_PROTECTABLE, order_id=entry_id, problems=problems
        )
