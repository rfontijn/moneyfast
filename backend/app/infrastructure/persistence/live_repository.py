"""Live persistence only; transactions are owned by the ledger."""

from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.persistence.live_records import (
    LiveApprovalRecord,
    LiveFillRecord,
    LiveIncidentRecord,
    LiveOrderRecord,
    LivePolicyRecord,
    LivePositionRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading.models import (
    AllocationReservation,
    ExchangeStatus,
    LiveFill,
    LiveOrder,
    LivePosition,
    OrderStatus,
    ReconciliationIncident,
)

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
