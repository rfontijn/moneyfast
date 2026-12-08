"""Transactional live ledger. No exchange calls or execution hooks."""

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import TimeFrame
from app.domain.market.values import UtcDatetime
from app.infrastructure.persistence.live_records import (
    LiveApprovalRecord,
    LiveIncidentRecord,
    LiveOrderRecord,
    LivePolicyRecord,
    LivePositionRecord,
    LiveProposalRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.infrastructure.persistence.live_repository import LiveRepository
from app.live_trading.limits import LIVE_CAP_EUR
from app.live_trading.models import (
    EntryOrderSpec,
    ExchangeStatus,
    FillSource,
    IncidentType,
    LiveAllocationPolicy,
    LiveApproval,
    LiveFill,
    LiveOrder,
    LivePortfolio,
    LivePosition,
    LiveTradingState,
    OrderRole,
    OrderSnapshot,
    OrderStatus,
    PositionOverview,
    PositionStatus,
    ProtectionView,
    Reason,
    ReconciliationIncident,
    ReservationStatus,
    TradingStatus,
    TriggerReference,
)
from app.live_trading.proposals import LiveProposal, LiveProposalStatus, ProposalTerms
from app.live_trading.rules import (
    ZERO,
    accounting_context,
    allocated_quote,
    available_quote,
    can_submit_entry,
    max_entry_cost,
    order_totals_match,
    protection_matches,
    reconcile_fill,
    reported_quote_fee_covered,
)
from app.paper_trading.inputs import SignalKey
from app.risk.models import RiskAssessment

_UTC: TypeAdapter[datetime] = TypeAdapter(UtcDatetime)
_REASON: TypeAdapter[str] = TypeAdapter(Reason)
_TERMINAL = {
    OrderStatus.FILLED,
    OrderStatus.CANCELED,
    OrderStatus.EXPIRED,
    OrderStatus.REJECTED,
    OrderStatus.RELEASED,
}
# An entry that ended with some fills but not all: FOK may still do this (B-01).
_PARTIAL_END = {OrderStatus.CANCELED, OrderStatus.EXPIRED}
_TERMINAL_EXCHANGE = {ExchangeStatus.FILLED, ExchangeStatus.CANCELED, ExchangeStatus.EXPIRED}
_OPEN_STOP = {OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED}
_EXCHANGE_STATUS = {
    ExchangeStatus.NEW: OrderStatus.OPEN,
    ExchangeStatus.AWAITING_TRIGGER: OrderStatus.OPEN,
    ExchangeStatus.PARTIALLY_FILLED: OrderStatus.PARTIALLY_FILLED,
    ExchangeStatus.FILLED: OrderStatus.FILLED,
    ExchangeStatus.CANCELED: OrderStatus.CANCELED,
    ExchangeStatus.EXPIRED: OrderStatus.EXPIRED,
}
_INCIDENT_TEXT = {
    IncidentType.UNKNOWN_SUBMIT: "Order submission outcome is unknown.",
    IncidentType.ORDER_CONFLICT: "Order identity or status conflicts with the ledger.",
    IncidentType.FILL_CONFLICT: "REST fill conflicts with an existing fill.",
    IncidentType.FEE_CURRENCY: "Fill fee currency is not supported.",
    IncidentType.ORDER_TOTALS: "Order totals do not match the REST fill ledger.",
    IncidentType.ENTRY_TERMS: "The entry filled outside the approved terms.",
    IncidentType.POSITION_BALANCE: "Fills do not reconcile to a valid position balance.",
    IncidentType.PROTECTION: "The position does not have exactly one matching open stop.",
    IncidentType.ALLOCATION: "Reconciled allocation exceeds its approved budget.",
}


class LiveLedgerError(ValueError):
    """The requested ledger operation violates an invariant."""


class LiveProposalNotFoundError(LiveLedgerError):
    """No live proposal has this ID."""


class LiveProposalConflictError(LiveLedgerError):
    """The proposal ID or its signal already belongs to another live proposal."""


class LiveTradingLedger:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    def _now(self, now: datetime) -> datetime:
        """Return the later of the caller's time and the clock. Call under the ledger lock."""
        return max(now, _UTC.validate_python(self._clock(), strict=True))

    @asynccontextmanager
    async def _transaction(
        self,
    ) -> AsyncIterator[tuple[LiveRepository, LiveStateRecord, LivePolicyRecord | None]]:
        async with self._sessions() as session, session.begin():
            repo = LiveRepository(session)
            state = await repo.lock_state()
            policy = await repo.lock_policy()
            yield repo, state, policy

    async def set_allocation_policy(self, policy: LiveAllocationPolicy) -> None:
        async with self._transaction() as (repo, state, current):
            if state.status != TradingStatus.DISABLED:
                raise LiveLedgerError("disable live administration before changing the cap")
            positions, reservations = await repo.allocation()
            if available_quote(policy, positions, reservations) < ZERO:
                raise LiveLedgerError("cap is below existing allocation")
            if current is None:
                repo.session.add(LivePolicyRecord(id=1, **policy.model_dump()))
            else:
                current.cap_quote = policy.cap_quote

    async def set_state(self, status: TradingStatus) -> LiveTradingState:
        if status not in {TradingStatus.ARMED, TradingStatus.DISABLED}:
            raise LiveLedgerError("only armed or disabled may be requested")
        async with self._transaction() as (repo, state, policy):
            incidents = await repo.open_incidents()
            if status == TradingStatus.ARMED:
                if incidents or policy is None:
                    raise LiveLedgerError(
                        "arming requires an allocation policy and no open incidents"
                    )
                positions, reservations = await repo.allocation()
                if (
                    any(p.status == PositionStatus.NEEDS_REVIEW for p in positions)
                    or any(r.status == ReservationStatus.HELD for r in reservations)
                    or available_quote(
                        LiveAllocationPolicy(cap_quote=policy.cap_quote), positions, reservations
                    )
                    < ZERO
                ):
                    raise LiveLedgerError("arming requires reconciled positions and allocation")
            state.status = TradingStatus.BLOCKED if incidents else status
            state.block_reasons = sorted({incident.kind for incident in incidents})
            return self._state(state)

    async def reserve_entry(
        self,
        approval: LiveApproval,
        order_spec: EntryOrderSpec,
        now: datetime,
        *,
        risk_hash: str | None = None,
        required_cap: Decimal | None = None,
        proposal_id: UUID | None = None,
    ) -> LiveOrder:
        """Reserve the entry. ``required_cap`` demands exactly this policy under the lock.

        With ``proposal_id``, the approval and order must match that pending, unexpired
        proposal exactly; the proposal becomes approved in the same transaction.
        """
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, policy):
            # Judge the approval at the time the lock is held, not when the call started.
            now = self._now(now)
            if policy is None:
                raise LiveLedgerError("live allocation policy is missing")
            if required_cap is not None and policy.cap_quote != required_cap:
                raise LiveLedgerError("live allocation policy is not the required cap")
            if await repo.approval(approval.proposal_hash) is not None:
                raise LiveLedgerError("approval has already been used")
            if await repo.identity_taken(order_spec.id, order_spec.client_order_id):
                raise LiveLedgerError("live order identity has already been used")
            proposal = None
            if proposal_id is not None:
                proposal = await repo.lock_proposal(proposal_id)
                if proposal is None or not _approves(
                    _proposal(proposal), approval, order_spec, now
                ):
                    raise LiveLedgerError("approval does not match a pending, unexpired proposal")
            positions, reservations = await repo.allocation()
            if not can_submit_entry(
                self._state(state),
                LiveAllocationPolicy(cap_quote=policy.cap_quote),
                await repo.open_incidents(),
                approval,
                now,
                spec=order_spec,
                allocated=allocated_quote(positions, reservations),
            ):
                raise LiveLedgerError("entry is not permitted by state, approval or allocation")
            order = LiveOrder(
                id=order_spec.id,
                client_order_id=order_spec.client_order_id,
                market=order_spec.market,
                role=OrderRole.ENTRY,
                side="buy",
                order_type="limit",
                time_in_force="FOK",
                amount=order_spec.amount,
                limit_price=order_spec.limit_price,
                approval_hash=approval.proposal_hash,
                risk_hash=risk_hash,
                status=OrderStatus.PREPARED,
                created_at=now,
                updated_at=now,
            )
            repo.session.add(LiveApprovalRecord(**approval.model_dump()))
            await repo.session.flush()
            repo.session.add(LiveOrderRecord(**order.model_dump()))
            await repo.session.flush()
            maximum = max_entry_cost(order_spec)
            repo.session.add(
                LiveReservationRecord(
                    entry_id=order.id,
                    maximum_quote=maximum,
                    reserved_quote=maximum,
                    max_taker_fee_rate=order_spec.max_taker_fee_rate,
                    status=ReservationStatus.ACTIVE,
                )
            )
            if proposal is not None:
                proposal.status = LiveProposalStatus.APPROVED.value
                proposal.entry_id = order.id
                proposal.updated_at = max(proposal.updated_at, now)
            return order

    async def register_protective_stop(self, order: LiveOrder, now: datetime) -> None:
        """Record local protective order identity, without sending an order."""
        now = _UTC.validate_python(now, strict=True)
        if (
            order.role != OrderRole.PROTECTIVE_STOP
            or order.entry_id is None
            or order.status != OrderStatus.PREPARED
            or order.exchange_order_id is not None
            or order.exchange_status is not None
            or order.totals_pending
            or not order.created_at <= order.updated_at <= now
        ):
            raise LiveLedgerError("expected a prepared protective stop without exchange state")
        async with self._transaction() as (repo, _, _):
            entry = await self._entry(repo, order.entry_id)
            stops = await repo.lock_stops(entry.id)
            position = await repo.session.get(LivePositionRecord, entry.id, with_for_update=True)
            approval = await repo.approval(entry.approval_hash or "")
            if (
                not await self._protectable(repo, entry, position, order.amount)
                or entry.market != order.market
                or approval is None
                or approval.stop_trigger != order.trigger_price
                or approval.trigger_reference != order.trigger_reference
                or order.amount > approval.max_protect_base
                or not now < approval.protection_deadline
                or stops
            ):
                raise LiveLedgerError("stop does not match a fully filled entry or already exists")
            if await repo.identity_taken(order.id, order.client_order_id):
                raise LiveLedgerError("live order identity has already been used")
            repo.session.add(LiveOrderRecord(**order.model_dump()))

    async def mark_submitting(self, order_id: UUID, now: datetime) -> None:
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, _):
            # Judge the approval at the time the lock is held, not when the call started.
            now = self._now(now)
            entry, order = await self._order(repo, order_id)
            if order.status != OrderStatus.PREPARED or now < order.updated_at:
                raise LiveLedgerError("only a prepared order may be marked submitting")
            if order.id == entry.id:
                approval = await repo.approval(entry.approval_hash or "")
                if (
                    state.status != TradingStatus.ARMED
                    or await repo.open_incidents()
                    or approval is None
                    or not approval.approved_at <= now < approval.expires_at
                ):
                    raise LiveLedgerError("live state or approval no longer permits submission")
            else:
                # The single protective stop may be sent while trading is blocked; it never
                # unblocks entries or resolves incidents (TASK-025D0, B-14).
                position = await repo.session.get(
                    LivePositionRecord, entry.id, with_for_update=True
                )
                approval = await repo.approval(entry.approval_hash or "")
                if (
                    not await self._protectable(repo, entry, position, order.amount)
                    or approval is None
                    or order.amount > approval.max_protect_base
                    or not now < approval.protection_deadline
                ):
                    raise LiveLedgerError("protective stop no longer matches the entry position")
            order.status = OrderStatus.SUBMITTING
            order.updated_at = now

    async def mark_unknown(self, order_id: UUID, now: datetime) -> None:
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, policy):
            entry, order = await self._order(repo, order_id)
            if order.status == OrderStatus.UNKNOWN:
                return
            if order.status != OrderStatus.SUBMITTING or now < order.updated_at:
                raise LiveLedgerError("only a submitting order can become unknown")
            order.status = OrderStatus.UNKNOWN
            order.updated_at = now
            await self._flag(repo, state, IncidentType.UNKNOWN_SUBMIT, now, order_id=order.id)
            await self._reconcile_position(repo, state, policy, entry, now)

    async def mark_rejected(self, order_id: UUID, now: datetime) -> None:
        """Record a definitive exchange rejection of a submitting order (B-12).

        The caller decides definitiveness from the proven contract; anything else must use
        ``mark_unknown``. A rejected entry releases its reservation. A rejected stop leaves the
        position unprotected, so its protection incident and blocked state remain.
        """
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, policy):
            now = self._now(now)
            entry, order = await self._order(repo, order_id)
            if (
                order.status != OrderStatus.SUBMITTING
                or order.exchange_order_id is not None
                or order.exchange_status is not None
                or now < order.updated_at
            ):
                raise LiveLedgerError("only a submitting order without exchange state is rejected")
            order.status = OrderStatus.REJECTED
            order.updated_at = now
            await self._reconcile_position(repo, state, policy, entry, now)

    async def recover_submitting(self, now: datetime) -> list[UUID]:
        """Mark every order left in ``submitting`` as unknown; returns their IDs.

        Run only while no submission is in flight, such as at startup. The send may or may
        not have happened, so each one opens an incident, blocks and keeps its reservation.
        Nothing is retried or released (B-08).
        """
        now = _UTC.validate_python(now, strict=True)
        async with self._sessions() as session:
            order_ids = await LiveRepository(session).submitting_order_ids()
        for order_id in order_ids:
            await self.mark_unknown(order_id, max(now, self._clock()))
        return order_ids

    async def state(self) -> LiveTradingState:
        """Read only: the current live trading state."""
        async with self._sessions() as session:
            row = await session.get(LiveStateRecord, 1)
            if row is None:
                raise LiveLedgerError("live state is missing")
            return self._state(row)

    async def incidents(self, *, open_only: bool) -> list[ReconciliationIncident]:
        """Read only: incidents ordered by opening time; resolved ones stay recorded."""
        async with self._sessions() as session:
            return await LiveRepository(session).incidents(open_only=open_only)

    async def proposals(self, *, pending_only: bool, limit: int) -> list[LiveProposal]:
        """Read only: proposals, newest first."""
        async with self._sessions() as session:
            rows = await LiveRepository(session).proposals(pending_only=pending_only, limit=limit)
            return [_proposal(row) for row in rows]

    async def positions(self, *, open_only: bool, limit: int) -> list[PositionOverview]:
        """Read only: positions, newest entry first, with their single protective stop."""
        async with self._sessions() as session:
            rows = await LiveRepository(session).position_rows(open_only=open_only, limit=limit)
            return [
                PositionOverview(
                    entry=_live_order(entry),
                    position=LivePosition.model_validate(
                        position, from_attributes=True, strict=False
                    ),
                    approval=None
                    if approval is None
                    else LiveApproval.model_validate(approval, from_attributes=True, strict=False),
                    stop=None if stop is None else _live_order(stop),
                )
                for position, entry, approval, stop in rows
            ]

    async def create_proposal(self, proposal: LiveProposal) -> tuple[LiveProposal, bool]:
        """Store a pending proposal. Returns the stored proposal and whether it is new.

        Repeating the same proposal ID for the same signal returns the stored proposal. Any
        other reuse of the ID or of the signal is a conflict: one proposal per signal.
        """
        if proposal.status is not LiveProposalStatus.PENDING:
            raise LiveLedgerError("only a pending proposal can be stored")
        async with self._transaction() as (repo, _, _):
            existing = await repo.lock_proposal(proposal.id)
            if existing is not None:
                stored = _proposal(existing)
                if stored.signal_key != proposal.signal_key:
                    raise LiveProposalConflictError("proposal ID belongs to another signal")
                return stored, False
            if await repo.proposal_for_signal(proposal.signal_key) is not None:
                raise LiveProposalConflictError("this signal already has a live proposal")
            repo.session.add(_proposal_record(proposal))
            return proposal, True

    async def proposal(self, proposal_id: UUID) -> LiveProposal | None:
        """Read only: one stored proposal."""
        async with self._sessions() as session:
            row = await session.get(LiveProposalRecord, proposal_id)
            return None if row is None else _proposal(row)

    async def cancel_proposal(self, proposal_id: UUID, now: datetime) -> LiveProposal:
        """Cancel a pending proposal. Cancelling twice is harmless; approved stays approved."""
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, _, _):
            row = await repo.lock_proposal(proposal_id)
            if row is None:
                raise LiveProposalNotFoundError("live proposal not found")
            if row.status == LiveProposalStatus.APPROVED:
                raise LiveLedgerError("an approved proposal cannot be cancelled")
            if row.status == LiveProposalStatus.PENDING:
                row.status = LiveProposalStatus.CANCELLED.value
                row.updated_at = max(row.updated_at, self._now(now))
            return _proposal(row)

    async def portfolio(self, market: str, now: datetime) -> LivePortfolio:
        """Read only: the ledger figures for a risk assessment of ``market`` at ``now``.

        A missing policy counts as the fixed live cap. Reservations are re-checked under the
        ledger lock when an entry is reserved; this read is advisory input only.
        """
        now = _UTC.validate_python(now, strict=True)
        async with self._sessions() as session:
            repo = LiveRepository(session)
            row = await session.get(LivePolicyRecord, 1)
            cap = LIVE_CAP_EUR if row is None else row.cap_quote
            positions, reservations = await repo.allocation()
            entries = {p.entry_id for p in positions} | {r.entry_id for r in reservations}
            markets = await repo.entry_markets(entries)
            daily_loss = await self._daily_loss(repo, now)
            with localcontext(accounting_context()):
                exposure = sum(
                    (p.cost_quote for p in positions if markets.get(p.entry_id) == market), ZERO
                ) + sum(
                    (r.reserved_quote for r in reservations if markets.get(r.entry_id) == market),
                    ZERO,
                )
                available = cap - allocated_quote(positions, reservations)
            return LivePortfolio(
                cap_quote=cap,
                available_quote=available,
                daily_loss=daily_loss,
                open_positions=len(entries),
                instrument_exposure=exposure,
            )

    async def daily_loss(self, now: datetime) -> Decimal:
        """Read only: realised losses of positions closed on the UTC day of ``now``."""
        now = _UTC.validate_python(now, strict=True)
        async with self._sessions() as session:
            return await self._daily_loss(LiveRepository(session), now)

    @staticmethod
    async def _daily_loss(repo: LiveRepository, now: datetime) -> Decimal:
        """Entry cost minus stop proceeds after EUR fees, per position; only losses count.

        Base-asset fees on a sale reduce the base sold, not the EUR proceeds. A position
        counts on the day of any of its stop fills, so a close at midnight is never missed.
        """
        start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        total = ZERO
        for position in await repo.closed_positions_with_stop_fills_since(start):
            fills = [
                fill
                for stop in await repo.stops(position.entry_id)
                for fill in await repo.fills(stop)
            ]
            with localcontext(accounting_context()):
                proceeds = sum((fill.amount * fill.price for fill in fills), ZERO) - _fees(
                    fills, "EUR"
                )
                loss = position.cost_quote - proceeds
                if loss > ZERO:
                    total += loss
        return total

    async def release_unknown(self, order_id: UUID, reason: str, now: datetime) -> None:
        """Release an unknown order the operator confirmed never reached the exchange (B-08).

        Only an unknown order without exchange identity, status or fills qualifies. It becomes
        ``released``; its unknown-submit incidents are resolved with ``reason`` and stay
        recorded. Other incidents, the blocked state and trading status are left alone. A
        released stop leaves its position unprotected, which keeps a protection incident open.
        """
        reason = _REASON.validate_python(reason, strict=True)
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, policy):
            now = self._now(now)
            entry, order = await self._order(repo, order_id)
            if (
                order.status != OrderStatus.UNKNOWN
                or order.exchange_order_id is not None
                or order.exchange_status is not None
                or order.totals_pending
                or now < order.updated_at
            ):
                raise LiveLedgerError("only an unknown order without exchange state is released")
            order.status = OrderStatus.RELEASED
            order.updated_at = now
            for incident in await repo.lock_open_incidents(order.id):
                if incident.kind == IncidentType.UNKNOWN_SUBMIT and now >= incident.opened_at:
                    incident.resolved_at = now
                    incident.resolution_reason = reason
            await repo.session.flush()
            await self._reconcile_position(repo, state, policy, entry, now)
            await repo.session.flush()
            if state.status == TradingStatus.BLOCKED:
                state.block_reasons = sorted({item.kind for item in await repo.open_incidents()})

    async def allocation_policy(self) -> LiveAllocationPolicy | None:
        """Read only: the current allocation policy."""
        async with self._sessions() as session:
            row = await session.get(LivePolicyRecord, 1)
            return None if row is None else LiveAllocationPolicy(cap_quote=row.cap_quote)

    async def entries_needing_protection(self) -> list[UUID]:
        """Read only: entries with an open position that never had a protective stop.

        Includes positions under review, such as the missing-stop protection incident itself.
        Whether a stop may be placed now is decided by the execution service (B-14).
        """
        async with self._sessions() as session:
            return await LiveRepository(session).unprotected_entry_ids()

    async def protection_view(self, entry_id: UUID) -> ProtectionView | None:
        """Read only: what is needed to decide on the single protective stop of an entry."""
        async with self._sessions() as session:
            repo = LiveRepository(session)
            entry = await session.get(LiveOrderRecord, entry_id)
            if entry is None or entry.role != OrderRole.ENTRY:
                return None
            approval = await repo.approval(entry.approval_hash or "")
            if approval is None:
                return None
            position = await session.get(LivePositionRecord, entry_id)
            fills = await repo.fills(entry)
            return ProtectionView(
                entry=_live_order(entry),
                approval=LiveApproval.model_validate(approval, from_attributes=True, strict=False),
                net_base=None if position is None else position.net_base,
                has_stop=await repo.stop_exists(entry_id),
                fills_settled=bool(fills) and all(fill.settled for fill in fills),
            )

    async def release_expired_entry(self, order_id: UUID, now: datetime) -> None:
        """Release only a never-submitted entry whose approval has expired."""
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, policy):
            entry = await self._entry(repo, order_id)
            approval = await repo.approval(entry.approval_hash or "")
            if (
                entry.status != OrderStatus.PREPARED
                or entry.exchange_order_id is not None
                or entry.exchange_status is not None
                or entry.totals_pending
                or approval is None
                or now < approval.expires_at
                or now < entry.updated_at
            ):
                raise LiveLedgerError("only an expired, never-submitted entry may be released")
            entry.status = OrderStatus.EXPIRED
            entry.updated_at = now
            await self._reconcile_position(repo, state, policy, entry, now)

    async def apply_order_snapshot(self, snapshot: OrderSnapshot) -> None:
        async with self._transaction() as (repo, state, policy):
            entry, order = await self._order(repo, snapshot.order_id)
            now = snapshot.observed_at
            if now < order.updated_at:
                return
            existing = await repo.find_order(snapshot.market, snapshot.exchange_order_id)
            target = _EXCHANGE_STATUS[snapshot.status]
            if (
                snapshot.market != order.market
                or snapshot.client_order_id != order.client_order_id
                or order.exchange_order_id not in {None, snapshot.exchange_order_id}
                or (existing is not None and existing.id != order.id)
                or (order.status in _TERMINAL and order.status != target)
                or (order.status == OrderStatus.PARTIALLY_FILLED and target == OrderStatus.OPEN)
                # Only a submitted order may gain its first exchange identity. This rejects
                # never-submitted orders, including entries expired and released locally.
                or (
                    order.exchange_order_id is None
                    and order.status not in {OrderStatus.SUBMITTING, OrderStatus.UNKNOWN}
                )
                or (
                    order.role == OrderRole.ENTRY
                    and snapshot.status == ExchangeStatus.AWAITING_TRIGGER
                )
            ):
                # Only matching identity can invalidate this order's prior confirmation.
                # Keep the last accepted status until a consistent snapshot resolves it.
                if (
                    snapshot.market == order.market
                    and snapshot.client_order_id == order.client_order_id
                    and order.exchange_order_id == snapshot.exchange_order_id
                ):
                    order.totals_pending = True
                    order.updated_at = now
                    await self._reconcile_position(repo, state, policy, entry, now)
                await self._flag(repo, state, IncidentType.ORDER_CONFLICT, now, order_id=order.id)
                return

            # Persist identity even when fills have not yet arrived. Do not release funds on
            # terminal status until the REST fill ledger agrees with the provider totals.
            order.exchange_order_id = snapshot.exchange_order_id
            order.exchange_status = snapshot.status
            order.restatement_reason = snapshot.restatement_reason
            order.updated_at = now
            fills = await repo.fills(order)
            consistent_status = (
                (target != OrderStatus.FILLED or snapshot.filled_amount == order.amount)
                and (
                    target != OrderStatus.PARTIALLY_FILLED
                    or ZERO < snapshot.filled_amount < order.amount
                )
                and (target != OrderStatus.OPEN or snapshot.filled_amount == ZERO)
            )
            reservation = await repo.session.get(LiveReservationRecord, entry.id)
            if reservation is None:
                raise LiveLedgerError("entry allocation records are incomplete")
            totals_match = (
                consistent_status
                and snapshot.filled_amount <= order.amount
                and order_totals_match(order.amount, fills, snapshot)
                # A reported EUR fee above the booked fees and remaining buffer would
                # under-allocate the budget if it were accepted.
                and reported_quote_fee_covered(fills, snapshot, reservation.max_taker_fee_rate)
            )
            order.totals_pending = not totals_match
            if not totals_match:
                await self._flag(repo, state, IncidentType.ORDER_TOTALS, now, order_id=order.id)
            else:
                order.status = target
            await self._reconcile_position(repo, state, policy, entry, now)

    async def record_fill(self, fill: LiveFill, now: datetime) -> None:
        now = _UTC.validate_python(now, strict=True)
        if fill.source == FillSource.WS_FILL:
            return
        async with self._transaction() as (repo, state, policy):
            # Take the processing time under the ledger lock. A snapshot observed while this
            # transaction waited for the lock must not certify the totals booked here.
            now = self._now(now)
            found = await repo.find_order(fill.market, fill.exchange_order_id)
            if found is None:
                raise LiveLedgerError("fill does not belong to a known ScalpAI order")
            entry, order = await self._order(repo, found.id)
            prior = next((f for f in await repo.fills(order) if f.fill_id == fill.fill_id), None)
            decision = reconcile_fill(prior, fill)
            if decision.incident is not None:
                # Keep the original booking, but no longer treat the order totals as
                # reconciled. This holds the allocation until a consistent snapshot follows.
                order.totals_pending = True
                order.updated_at = max(order.updated_at, now)
                await self._flag(
                    repo, state, decision.incident, now, order_id=order.id, fill_id=fill.fill_id
                )
                await self._reconcile_position(repo, state, policy, entry, now)
            if decision.write is not None:
                # A previous terminal snapshot cannot certify totals after a new fill
                # or a fee settlement. Require fresh REST totals before releasing funds;
                # a snapshot observed before this fill was processed cannot certify them.
                # This also applies when only the exchange already reported a terminal status.
                terminal = order.status in _TERMINAL or order.exchange_status in _TERMINAL_EXCHANGE
                await repo.save_fill(decision.write)
                await repo.session.flush()
                if terminal:
                    order.totals_pending = True
                    # Read the clock after the fill is written, still under the lock, so a
                    # snapshot observed before the booking completed cannot certify it.
                    order.updated_at = max(order.updated_at, self._now(now))
                await self._reconcile_position(repo, state, policy, entry, now)

    async def orders_requiring_reconciliation(self) -> list[LiveOrder]:
        """Read only: submitted orders whose exchange outcome is not yet reconciled.

        Sorted by (created_at, id). Prepared orders are never included.
        """
        async with self._sessions() as session:
            return await LiveRepository(session).reconciliation_candidates()

    async def order_by_exchange_id(self, market: str, exchange_order_id: str) -> LiveOrder | None:
        """Read only: the local order with exactly this market and exchange order ID."""
        async with self._sessions() as session:
            row = await LiveRepository(session).find_order(market, exchange_order_id)
            return None if row is None else _live_order(row)

    async def order_by_client_id(self, client_order_id: UUID) -> LiveOrder | None:
        """Read only: the local order with exactly this client order ID."""
        async with self._sessions() as session:
            row = await LiveRepository(session).find_order_by_client_id(client_order_id)
            return None if row is None else _live_order(row)

    async def open_incident_once(self, incident: ReconciliationIncident) -> bool:
        """Open the incident unless an equal one is still open; block trading either way.

        Equal means the same kind, order, fill and description. Returns whether it was opened.
        """
        if incident.resolved_at is not None or incident.resolution_reason is not None:
            raise LiveLedgerError("cannot open an already resolved incident")
        async with self._transaction() as (repo, state, _):
            if incident.order_id is not None:
                await self._order(repo, incident.order_id)
            self._block(state, incident.kind)
            if any(
                (item.kind, item.order_id, item.fill_id, item.description)
                == (incident.kind, incident.order_id, incident.fill_id, incident.description)
                for item in await repo.open_incidents()
            ):
                return False
            if await repo.session.get(LiveIncidentRecord, incident.id) is not None:
                raise LiveLedgerError("incident ID has already been used")
            repo.session.add(LiveIncidentRecord(**incident.model_dump()))
            return True

    async def open_incident(self, incident: ReconciliationIncident) -> ReconciliationIncident:
        if incident.resolved_at is not None or incident.resolution_reason is not None:
            raise LiveLedgerError("cannot open an already resolved incident")
        async with self._transaction() as (repo, state, _):
            if incident.order_id is not None:
                await self._order(repo, incident.order_id)
            if await repo.session.get(LiveIncidentRecord, incident.id) is not None:
                raise LiveLedgerError("incident ID has already been used")
            repo.session.add(LiveIncidentRecord(**incident.model_dump()))
            self._block(state, incident.kind)
            return incident

    async def resolve_incident(self, incident_id: UUID, reason: str, now: datetime) -> None:
        reason = _REASON.validate_python(reason, strict=True)
        now = _UTC.validate_python(now, strict=True)
        async with self._transaction() as (repo, state, _):
            incident = await repo.session.get(LiveIncidentRecord, incident_id, with_for_update=True)
            if incident is None or incident.resolved_at is not None or now < incident.opened_at:
                raise LiveLedgerError("expected an open incident and a valid resolution time")
            incident.resolved_at = now
            incident.resolution_reason = reason
            await repo.session.flush()
            state.block_reasons = sorted({item.kind for item in await repo.open_incidents()})
            # Resolution never implicitly enables trading.

    @staticmethod
    def _state(row: LiveStateRecord) -> LiveTradingState:
        return LiveTradingState(
            status=TradingStatus(row.status),
            block_reasons=tuple(IncidentType(reason) for reason in row.block_reasons),
        )

    @staticmethod
    async def _entry(repo: LiveRepository, entry_id: UUID) -> LiveOrderRecord:
        entry = await repo.lock_order(entry_id)
        if entry is None or entry.role != OrderRole.ENTRY:
            raise LiveLedgerError("entry order not found")
        return entry

    async def _order(
        self, repo: LiveRepository, order_id: UUID
    ) -> tuple[LiveOrderRecord, LiveOrderRecord]:
        found = await repo.session.get(LiveOrderRecord, order_id)
        if found is None:
            raise LiveLedgerError("live order not found")
        entry = await self._entry(repo, found.entry_id if found.entry_id is not None else found.id)
        if entry.id == order_id:
            return entry, entry
        order = await repo.lock_order(order_id)
        if order is None:
            raise LiveLedgerError("live order not found")
        return entry, order

    @staticmethod
    async def _protectable(
        repo: LiveRepository,
        entry: LiveOrderRecord,
        position: LivePositionRecord | None,
        amount: Decimal,
    ) -> bool:
        """Whether a stop of exactly ``amount`` matches the confirmed, settled entry position.

        A fully filled entry qualifies, and so does an entry that ended partially filled
        (B-01/B-14). Incidents and the blocked state are deliberately not consulted here.
        """
        if entry.totals_pending or position is None or position.net_base != amount:
            return False
        fills = await repo.fills(entry)
        if not fills or not all(fill.settled for fill in fills):
            return False
        if entry.status == OrderStatus.FILLED:
            return True
        with localcontext(accounting_context()):
            filled = sum((fill.amount for fill in fills), ZERO)
        return entry.status in _PARTIAL_END and ZERO < filled < entry.amount

    @staticmethod
    def _block(state: LiveStateRecord, kind: IncidentType) -> None:
        state.status = TradingStatus.BLOCKED
        state.block_reasons = sorted({*state.block_reasons, kind})

    async def _flag(
        self,
        repo: LiveRepository,
        state: LiveStateRecord,
        kind: IncidentType,
        now: datetime,
        *,
        order_id: UUID,
        fill_id: str | None = None,
    ) -> None:
        self._block(state, kind)
        if any(
            incident.kind == kind and incident.order_id == order_id and incident.fill_id == fill_id
            for incident in await repo.open_incidents()
        ):
            return
        repo.session.add(
            LiveIncidentRecord(
                id=uuid4(),
                kind=kind,
                severity="critical",
                order_id=order_id,
                fill_id=fill_id,
                description=_INCIDENT_TEXT[kind],
                opened_at=now,
            )
        )

    async def _reconcile_position(
        self,
        repo: LiveRepository,
        state: LiveStateRecord,
        policy: LivePolicyRecord | None,
        entry: LiveOrderRecord,
        now: datetime,
    ) -> None:
        stops = await repo.lock_stops(entry.id)
        await repo.session.get(LivePositionRecord, entry.id, with_for_update=True)
        reservation = await repo.session.get(LiveReservationRecord, entry.id, with_for_update=True)
        limit_price = entry.limit_price
        if reservation is None or limit_price is None or policy is None:
            raise LiveLedgerError("entry allocation records are incomplete")
        entry_fills = await repo.fills(entry)
        stop_fills = [(stop, await repo.fills(stop)) for stop in stops]
        base = entry.market.removesuffix("-EUR")
        issues: set[IncidentType] = set()
        totals_pending = entry.totals_pending or any(stop.totals_pending for stop in stops)
        for owner, fills in [(entry, entry_fills), *stop_fills]:
            for fill in fills:
                if fill.settled and fill.fee_currency not in {base, "EUR"}:
                    issues.add(IncidentType.FEE_CURRENCY)
                    await self._flag(
                        repo,
                        state,
                        IncidentType.FEE_CURRENCY,
                        now,
                        order_id=owner.id,
                        fill_id=fill.fill_id,
                    )

        with localcontext(accounting_context()):
            filled = sum((fill.amount for fill in entry_fills), ZERO)
            entry_quote = sum((fill.amount * fill.price for fill in entry_fills), ZERO)
            quote_fees = _fees(entry_fills, "EUR")
            cost = entry_quote + quote_fees
            net = filled - _fees(entry_fills, base)
            if filled > entry.amount or any(fill.price > limit_price for fill in entry_fills):
                issues.add(IncidentType.ENTRY_TERMS)
            if entry.status in _TERMINAL and ZERO < filled < entry.amount:
                issues.add(IncidentType.ENTRY_TERMS)

            remaining_stops = []
            for stop, fills in stop_fills:
                sold = sum((fill.amount for fill in fills), ZERO)
                net -= sold + _fees(fills, base)
                if sold > stop.amount:
                    issues.add(IncidentType.POSITION_BALANCE)
                if stop.status in _OPEN_STOP:
                    remaining_stops.append(max(ZERO, stop.amount - sold))

            all_fills = [*entry_fills, *(fill for _, fills in stop_fills for fill in fills)]
            settled = all(fill.settled for fill in all_fills)
            if (
                net < ZERO
                or (filled == ZERO and stop_fills)
                or (filled > ZERO and net == ZERO and not stop_fills)
            ):
                issues.add(IncidentType.POSITION_BALANCE)
            if (net > ZERO and not protection_matches(net, remaining_stops)) or (
                net <= ZERO and remaining_stops
            ):
                issues.add(IncidentType.PROTECTION)

            rate = reservation.max_taker_fee_rate
            pending_fees = sum(
                (fill.amount * fill.price * rate for fill in entry_fills if not fill.settled), ZERO
            )
            pending_fees += sum(
                (
                    fill.amount * fill.price * rate
                    for _, fills in stop_fills
                    for fill in fills
                    if not fill.settled
                ),
                ZERO,
            )
            if quote_fees > entry_quote * rate or cost + pending_fees > reservation.maximum_quote:
                issues.add(IncidentType.ALLOCATION)

            closed = (
                filled > ZERO
                and net == ZERO
                and settled
                and not issues
                and not totals_pending
                and entry.status in _TERMINAL
                and bool(stop_fills)
                and all(stop.status in _TERMINAL for stop, _ in stop_fills)
            )
            # Keep the full entry cost until the exit is reconciled and settled. Sale proceeds
            # never enter the cap calculation, including while the position is partially sold.
            pending = pending_fees
            if entry.status not in _TERMINAL:
                pending = max(pending, reservation.maximum_quote - cost)
            held = (
                totals_pending
                or entry.status == OrderStatus.UNKNOWN
                or any(stop.status == OrderStatus.UNKNOWN for stop in stops)
                or IncidentType.FEE_CURRENCY in issues
            )
            if held:
                pending = max(pending, reservation.maximum_quote - (ZERO if closed else cost))
            reservation.reserved_quote = pending
            if held:
                reservation.status = ReservationStatus.HELD
            elif pending:
                reservation.status = ReservationStatus.ACTIVE
            else:
                reservation.status = (
                    ReservationStatus.CONVERTED if filled else ReservationStatus.RELEASED
                )
            if filled or any(fills for _, fills in stop_fills):
                if issues or totals_pending:
                    position_status = PositionStatus.NEEDS_REVIEW
                else:
                    position_status = PositionStatus.CLOSED if closed else PositionStatus.OPEN
                await repo.save_position(
                    LivePosition(
                        entry_id=entry.id,
                        net_base=net,
                        cost_quote=cost,
                        protected_base=sum(remaining_stops, ZERO),
                        status=position_status,
                    )
                )

        positions, reservations = await repo.allocation()
        if allocated_quote(positions, reservations) > policy.cap_quote:
            issues.add(IncidentType.ALLOCATION)
        for issue in sorted(issues - {IncidentType.FEE_CURRENCY}):
            await self._flag(repo, state, issue, now, order_id=entry.id)


def _fees(fills: Sequence[LiveFill], currency: str) -> Decimal:
    return sum((fill.fee or ZERO for fill in fills if fill.fee_currency == currency), ZERO)


def _live_order(row: LiveOrderRecord) -> LiveOrder:
    return LiveOrder.model_validate(row, from_attributes=True, strict=False)


def _proposal(row: LiveProposalRecord) -> LiveProposal:
    return LiveProposal(
        id=row.id,
        proposal_hash=row.proposal_hash,
        signal_key=SignalKey(
            instrument_id=row.instrument_id,
            source=row.source,
            timeframe=TimeFrame(row.timeframe),
            candle_open_time=row.candle_open_time,
            strategy_id=row.strategy_id,
            strategy_version=row.strategy_version,
        ),
        terms=ProposalTerms(
            market=row.market,
            amount=row.amount,
            limit_price=row.limit_price,
            max_total_cost=row.max_total_cost,
            stop_trigger=row.stop_trigger,
            trigger_reference=TriggerReference(row.trigger_reference),
            take_profit=row.take_profit,
            max_taker_fee_rate=row.max_taker_fee_rate,
        ),
        risk_binding_hash=row.risk_binding_hash,
        risk_evaluated_at=row.risk_evaluated_at,
        assessment=RiskAssessment.model_validate(row.assessment, strict=False),
        status=LiveProposalStatus(row.status),
        entry_id=row.entry_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        updated_at=row.updated_at,
    )


def _proposal_record(proposal: LiveProposal) -> LiveProposalRecord:
    key = proposal.signal_key
    return LiveProposalRecord(
        id=proposal.id,
        proposal_hash=proposal.proposal_hash,
        instrument_id=key.instrument_id,
        source=key.source,
        timeframe=key.timeframe.value,
        candle_open_time=key.candle_open_time,
        strategy_id=key.strategy_id,
        strategy_version=key.strategy_version,
        **proposal.terms.model_dump(),
        risk_binding_hash=proposal.risk_binding_hash,
        risk_evaluated_at=proposal.risk_evaluated_at,
        assessment=proposal.assessment.model_dump(mode="json"),
        status=proposal.status.value,
        entry_id=proposal.entry_id,
        created_at=proposal.created_at,
        expires_at=proposal.expires_at,
        updated_at=proposal.updated_at,
    )


def _approves(
    proposal: LiveProposal, approval: LiveApproval, spec: EntryOrderSpec, now: datetime
) -> bool:
    """Whether the approval and order are exactly what this pending proposal offered."""
    terms = proposal.terms
    return (
        proposal.status is LiveProposalStatus.PENDING
        and now < proposal.expires_at
        and proposal.matches(spec)
        and approval.proposal_hash == proposal.proposal_hash
        and approval.market == terms.market
        and approval.amount == terms.amount
        and approval.max_limit_price == terms.limit_price
        and approval.max_total_cost == terms.max_total_cost
        and approval.stop_trigger == terms.stop_trigger
        and approval.trigger_reference == terms.trigger_reference
        and approval.take_profit == terms.take_profit
        and approval.max_protect_base == terms.amount
        and approval.risk_binding_hash == proposal.risk_binding_hash
        and approval.risk_evaluated_at == proposal.risk_evaluated_at
    )
