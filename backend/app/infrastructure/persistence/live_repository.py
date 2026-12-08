"""Live persistence only; transactions are owned by the ledger."""

from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.infrastructure.persistence.live_records import (
    LiveApprovalRecord,
    LiveFillRecord,
    LiveIncidentRecord,
    LiveOrderRecord,
    LivePolicyRecord,
    LivePositionRecord,
    LiveProposalRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading.models import (
    AllocationReservation,
    ExchangeStatus,
    LiveFill,
    LiveOrder,
    LivePosition,
    OrderRole,
    OrderStatus,
    PositionStatus,
    ReconciliationIncident,
)
from app.paper_trading.inputs import SignalKey

_ACTIVE = (
    OrderStatus.SUBMITTING.value,
    OrderStatus.UNKNOWN.value,
    OrderStatus.OPEN.value,
    OrderStatus.PARTIALLY_FILLED.value,
)
_TERMINAL = (OrderStatus.FILLED.value, OrderStatus.CANCELED.value, OrderStatus.EXPIRED.value)
_TERMINAL_EXCHANGE = (
    ExchangeStatus.FILLED.value,
    ExchangeStatus.CANCELED.value,
    ExchangeStatus.EXPIRED.value,
)


class LiveRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_state(self) -> LiveStateRecord:
        result = await self.session.execute(select(LiveStateRecord).with_for_update())
        return result.scalar_one()

    async def lock_policy(self) -> LivePolicyRecord | None:
        return await self.session.get(LivePolicyRecord, 1, with_for_update=True)

    async def lock_order(self, order_id: UUID) -> LiveOrderRecord | None:
        return await self.session.get(LiveOrderRecord, order_id, with_for_update=True)

    async def find_order(self, market: str, exchange_id: str) -> LiveOrderRecord | None:
        return await self.session.scalar(
            select(LiveOrderRecord).filter_by(market=market, exchange_order_id=exchange_id)
        )

    async def find_order_by_client_id(self, client_order_id: UUID) -> LiveOrderRecord | None:
        return await self.session.scalar(
            select(LiveOrderRecord).filter_by(client_order_id=client_order_id)
        )

    async def lock_stops(self, entry_id: UUID) -> list[LiveOrderRecord]:
        result = await self.session.scalars(
            select(LiveOrderRecord)
            .filter_by(entry_id=entry_id)
            .order_by(LiveOrderRecord.id)
            .with_for_update()
        )
        return list(result)

    async def stops(self, entry_id: UUID) -> list[LiveOrderRecord]:
        result = await self.session.scalars(
            select(LiveOrderRecord).filter_by(entry_id=entry_id).order_by(LiveOrderRecord.id)
        )
        return list(result)

    async def unprotected_entry_ids(self) -> list[UUID]:
        """Entries with a positive, not closed position and no protective stop ever."""
        any_stop = exists().where(LiveOrderRecord.entry_id == LivePositionRecord.entry_id)
        rows = await self.session.scalars(
            select(LivePositionRecord.entry_id)
            .where(
                LivePositionRecord.net_base > 0,
                LivePositionRecord.status != PositionStatus.CLOSED.value,
                ~any_stop,
            )
            .order_by(LivePositionRecord.entry_id)
        )
        return list(rows)

    async def stop_exists(self, entry_id: UUID) -> bool:
        found = await self.session.scalar(
            select(LiveOrderRecord.id).filter_by(entry_id=entry_id).limit(1)
        )
        return found is not None

    async def identity_taken(self, order_id: UUID, client_order_id: UUID) -> bool:
        existing = await self.session.scalar(
            select(LiveOrderRecord.id)
            .where(
                or_(
                    LiveOrderRecord.id == order_id,
                    LiveOrderRecord.client_order_id == client_order_id,
                )
            )
            .limit(1)
        )
        return existing is not None

    async def approval(self, proposal_hash: str) -> LiveApprovalRecord | None:
        return await self.session.get(LiveApprovalRecord, proposal_hash)

    async def fills(self, order: LiveOrderRecord) -> list[LiveFill]:
        if order.exchange_order_id is None:
            return []
        result = await self.session.scalars(
            select(LiveFillRecord).filter_by(
                market=order.market, exchange_order_id=order.exchange_order_id
            )
        )
        return [LiveFill.model_validate(row, from_attributes=True, strict=False) for row in result]

    async def save_fill(self, fill: LiveFill) -> None:
        await self.session.merge(LiveFillRecord(**fill.model_dump()))

    async def save_position(self, position: LivePosition) -> None:
        await self.session.merge(LivePositionRecord(**position.model_dump()))

    async def allocation(self) -> tuple[list[LivePosition], list[AllocationReservation]]:
        positions = await self.session.scalars(
            select(LivePositionRecord).where(LivePositionRecord.status != "closed")
        )
        reservations = await self.session.scalars(
            select(LiveReservationRecord).where(
                LiveReservationRecord.status.in_(("active", "held"))
            )
        )
        return (
            [
                LivePosition.model_validate(row, from_attributes=True, strict=False)
                for row in positions
            ],
            [
                AllocationReservation.model_validate(row, from_attributes=True, strict=False)
                for row in reservations
            ],
        )

    async def reconciliation_candidates(self) -> list[LiveOrder]:
        """Orders whose exchange outcome is not yet reconciled. Never prepared orders."""
        unsettled_fill = exists().where(
            LiveFillRecord.market == LiveOrderRecord.market,
            LiveFillRecord.exchange_order_id == LiveOrderRecord.exchange_order_id,
            LiveFillRecord.settled.is_(False),
        )
        rows = await self.session.scalars(
            select(LiveOrderRecord)
            .where(
                LiveOrderRecord.status != OrderStatus.PREPARED.value,
                or_(
                    LiveOrderRecord.status.in_(_ACTIVE),
                    LiveOrderRecord.totals_pending.is_(True),
                    and_(LiveOrderRecord.status.in_(_TERMINAL), unsettled_fill),
                    and_(
                        LiveOrderRecord.exchange_status.in_(_TERMINAL_EXCHANGE),
                        LiveOrderRecord.status.not_in(_TERMINAL),
                    ),
                ),
            )
            .order_by(LiveOrderRecord.created_at, LiveOrderRecord.id)
        )
        return [LiveOrder.model_validate(row, from_attributes=True, strict=False) for row in rows]

    async def submitting_order_ids(self) -> list[UUID]:
        """Orders persisted as submitting: their send may or may not have happened."""
        rows = await self.session.scalars(
            select(LiveOrderRecord.id)
            .filter_by(status=OrderStatus.SUBMITTING.value)
            .order_by(LiveOrderRecord.created_at, LiveOrderRecord.id)
        )
        return list(rows)

    async def open_incidents(self) -> list[ReconciliationIncident]:
        rows = await self.session.scalars(select(LiveIncidentRecord).filter_by(resolved_at=None))
        return [
            ReconciliationIncident.model_validate(row, from_attributes=True, strict=False)
            for row in rows
        ]

    async def incidents(self, *, open_only: bool) -> list[ReconciliationIncident]:
        query = select(LiveIncidentRecord)
        if open_only:
            query = query.filter_by(resolved_at=None)
        rows = await self.session.scalars(
            query.order_by(LiveIncidentRecord.opened_at, LiveIncidentRecord.id)
        )
        return [
            ReconciliationIncident.model_validate(row, from_attributes=True, strict=False)
            for row in rows
        ]

    async def lock_open_incidents(self, order_id: UUID) -> list[LiveIncidentRecord]:
        rows = await self.session.scalars(
            select(LiveIncidentRecord)
            .filter_by(order_id=order_id, resolved_at=None)
            .order_by(LiveIncidentRecord.id)
            .with_for_update()
        )
        return list(rows)

    async def position_rows(
        self, *, open_only: bool, limit: int
    ) -> list[
        tuple[
            LivePositionRecord, LiveOrderRecord, LiveApprovalRecord | None, LiveOrderRecord | None
        ]
    ]:
        """Positions, newest entry first, with their entry, approval and protective stop."""
        stop = aliased(LiveOrderRecord)
        query = (
            select(LivePositionRecord, LiveOrderRecord, LiveApprovalRecord, stop)
            .join(LiveOrderRecord, LiveOrderRecord.id == LivePositionRecord.entry_id)
            .outerjoin(
                LiveApprovalRecord,
                LiveApprovalRecord.proposal_hash == LiveOrderRecord.approval_hash,
            )
            .outerjoin(stop, stop.entry_id == LiveOrderRecord.id)
        )
        if open_only:
            query = query.where(LivePositionRecord.status != PositionStatus.CLOSED.value)
        rows = await self.session.execute(
            query.order_by(LiveOrderRecord.created_at.desc(), LiveOrderRecord.id).limit(limit)
        )
        return [(row[0], row[1], row[2], row[3]) for row in rows]

    async def proposals(self, *, pending_only: bool, limit: int) -> list[LiveProposalRecord]:
        """Proposals, newest first."""
        query = select(LiveProposalRecord)
        if pending_only:
            query = query.filter_by(status="pending")
        rows = await self.session.scalars(
            query.order_by(LiveProposalRecord.created_at.desc(), LiveProposalRecord.id).limit(limit)
        )
        return list(rows)

    async def lock_proposal(self, proposal_id: UUID) -> LiveProposalRecord | None:
        return await self.session.get(LiveProposalRecord, proposal_id, with_for_update=True)

    async def proposal_for_signal(self, key: SignalKey) -> LiveProposalRecord | None:
        return await self.session.scalar(
            select(LiveProposalRecord).filter_by(
                instrument_id=key.instrument_id,
                source=key.source,
                timeframe=key.timeframe.value,
                candle_open_time=key.candle_open_time,
                strategy_id=key.strategy_id,
                strategy_version=key.strategy_version,
            )
        )

    async def entry_markets(self, entry_ids: Iterable[UUID]) -> dict[UUID, str]:
        ids = set(entry_ids)
        if not ids:
            return {}
        rows = await self.session.execute(
            select(LiveOrderRecord.id, LiveOrderRecord.market).where(LiveOrderRecord.id.in_(ids))
        )
        return {row.id: row.market for row in rows}

    async def closed_positions_with_stop_fills_since(
        self, start: datetime
    ) -> list[LivePositionRecord]:
        """Closed positions whose protective stop has a REST fill at or after ``start``."""
        stop_fill_since = exists().where(
            LiveOrderRecord.entry_id == LivePositionRecord.entry_id,
            LiveOrderRecord.role == OrderRole.PROTECTIVE_STOP.value,
            LiveFillRecord.market == LiveOrderRecord.market,
            LiveFillRecord.exchange_order_id == LiveOrderRecord.exchange_order_id,
            LiveFillRecord.executed_at >= start,
        )
        rows = await self.session.scalars(
            select(LivePositionRecord)
            .where(LivePositionRecord.status == PositionStatus.CLOSED.value, stop_fill_since)
            .order_by(LivePositionRecord.entry_id)
        )
        return list(rows)
