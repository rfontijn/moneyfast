"""Read-only REST reconciliation of own live orders through the LiveTradingLedger.

The reconciler only reads exchange orders and reports what it saw to the ledger. It never
submits, amends or cancels orders, changes the trading state, resolves incidents, releases
reservations itself or estimates missing fills. WebSocket data is not used.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from app.domain.market.values import DomainModel
from app.live_trading.exchange import (
    ExchangeOrderRead,
    ExchangeOrderReader,
    ExchangeOrderView,
    PayloadDefect,
    ReadOutcome,
)
from app.live_trading.models import (
    IncidentType,
    LiveFill,
    LiveOrder,
    OrderSnapshot,
    ReconciliationIncident,
)
from app.live_trading.service import LiveLedgerError

MAX_READS = 3
logger = logging.getLogger(__name__)


class ReconciliationOutcome(StrEnum):
    RECONCILED = "reconciled"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    UNSTABLE = "unstable"
    CONFLICT = "conflict"
    LEDGER_REJECTED = "ledger_rejected"


class OrderReconciliation(DomainModel):
    order_id: UUID
    outcome: ReconciliationOutcome


class ReconciliationReport(DomainModel):
    results: tuple[OrderReconciliation, ...]
    # Orders not queried because the exchange rate-limited this cycle.
    skipped: tuple[UUID, ...] = ()


class ReconciliationLedger(Protocol):
    """The only ledger operations the reconciler may use."""

    async def orders_requiring_reconciliation(self) -> list[LiveOrder]: ...

    async def apply_order_snapshot(self, snapshot: OrderSnapshot) -> None: ...

    async def record_fill(self, fill: LiveFill, now: datetime) -> None: ...

    async def open_incident(self, incident: ReconciliationIncident) -> ReconciliationIncident: ...


FillKey = tuple[str, Decimal, bool, Decimal | None]


def _keys(view: ExchangeOrderView) -> frozenset[FillKey]:
    return frozenset((fill.fill_id, fill.amount, fill.settled, fill.fee) for fill in view.fills)


def _terms_differ(order: LiveOrder, view: ExchangeOrderView) -> bool:
    return (
        view.client_order_id != order.client_order_id
        or view.side != order.side
        or view.order_type != order.order_type
        # Protective stops carry no local time in force, so there is nothing to compare.
        or (order.time_in_force is not None and view.time_in_force != order.time_in_force)
    )


def _snapshot(order: LiveOrder, view: ExchangeOrderView, observed_at: datetime) -> OrderSnapshot:
    return OrderSnapshot(
        order_id=order.id,
        client_order_id=view.client_order_id,
        market=view.market,
        exchange_order_id=view.exchange_order_id,
        status=view.status,
        filled_amount=view.filled_amount,
        amount_remaining=view.amount_remaining,
        fee_paid=view.fee_paid,
        fee_currency=view.fee_currency,
        restatement_reason=view.restatement_reason,
        observed_at=observed_at,
    )


class OrderReconciler:
    def __init__(
        self,
        ledger: ReconciliationLedger,
        reader: ExchangeOrderReader,
        clock: Callable[[], datetime],
    ) -> None:
        self._ledger = ledger
        self._reader = reader
        self._clock = clock

    async def run_cycle(self) -> ReconciliationReport:
        """Reconcile every order that requires it once. A rate limit stops the cycle."""
        orders = await self._ledger.orders_requiring_reconciliation()
        results: list[OrderReconciliation] = []
        for index, order in enumerate(orders):
            try:
                outcome = await self._reconcile(order)
            except LiveLedgerError as error:
                # Ledger errors carry fixed texts; credentials never reach the ledger.
                logger.warning(
                    "live order reconciliation rejected by the ledger: %s",
                    error,
                    extra={"order_id": str(order.id)},
                )
                outcome = ReconciliationOutcome.LEDGER_REJECTED
            results.append(OrderReconciliation(order_id=order.id, outcome=outcome))
            if outcome == ReconciliationOutcome.RATE_LIMITED:
                return ReconciliationReport(
                    results=tuple(results),
                    skipped=tuple(item.id for item in orders[index + 1 :]),
                )
        return ReconciliationReport(results=tuple(results))

    async def _reconcile(self, order: LiveOrder) -> ReconciliationOutcome:
        observed_at, current = await self._read(order, order.exchange_order_id)
        if isinstance(current, ReconciliationOutcome):
            return current
        view = current
        if order.exchange_order_id is None:
            # Link the identity first so fills can be booked. A terminal status without
            # booked fills is expected to open an ORDER_TOTALS incident here.
            await self._ledger.apply_order_snapshot(_snapshot(order, view, observed_at))
        booked: frozenset[FillKey] = frozenset()
        for _ in range(MAX_READS - 1):
            await self._book(view, booked)
            booked = _keys(view)
            observed_at, current = await self._read(order, view.exchange_order_id)
            if isinstance(current, ReconciliationOutcome):
                return current
            view = current
            if _keys(view) == booked:
                # Only a read observed after all its fills were booked may certify totals.
                await self._ledger.apply_order_snapshot(_snapshot(order, view, observed_at))
                return ReconciliationOutcome.RECONCILED
        await self._book(view, booked)
        return ReconciliationOutcome.UNSTABLE

    async def _read(
        self, order: LiveOrder, exchange_order_id: str | None
    ) -> tuple[datetime, ExchangeOrderView | ReconciliationOutcome]:
        """Read the order once; return the verified view or the outcome that ends the cycle."""
        # The observation time is taken before the request is sent, never on receipt.
        observed_at = self._clock()
        try:
            if exchange_order_id is not None:
                read = await self._reader.get_order(
                    order.market, exchange_order_id=exchange_order_id
                )
            else:
                read = await self._reader.get_order(
                    order.market, client_order_id=order.client_order_id
                )
        except ValueError:
            logger.warning("live order could not be queried", extra={"order_id": str(order.id)})
            read = ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        return observed_at, await self._verified(order, read)

    async def _verified(
        self, order: LiveOrder, read: ExchangeOrderRead
    ) -> ExchangeOrderView | ReconciliationOutcome:
        if read.outcome == ReadOutcome.RATE_LIMITED:
            return ReconciliationOutcome.RATE_LIMITED
        if read.outcome == ReadOutcome.NOT_FOUND:
            # Not proof that the order does not exist: no ledger mutation.
            return ReconciliationOutcome.NOT_FOUND
        if not read.identity_verified:
            return ReconciliationOutcome.UNAVAILABLE
        if read.order is None:
            if read.defect == PayloadDefect.FILL:
                kind, text = IncidentType.FILL_CONFLICT, "Exchange reported an invalid fill"
            else:
                kind, text = IncidentType.ORDER_CONFLICT, "Exchange reported an invalid order"
            await self._incident(order, kind, text)
            return ReconciliationOutcome.CONFLICT
        if _terms_differ(order, read.order):
            await self._incident(
                order,
                IncidentType.ORDER_CONFLICT,
                "Exchange order side, type, time in force or client ID differs",
            )
            return ReconciliationOutcome.CONFLICT
        return read.order

    async def _book(self, view: ExchangeOrderView, booked: frozenset[FillKey]) -> None:
        for fill in view.fills:
            if (fill.fill_id, fill.amount, fill.settled, fill.fee) not in booked:
                await self._ledger.record_fill(fill, self._clock())

    async def _incident(self, order: LiveOrder, kind: IncidentType, description: str) -> None:
        await self._ledger.open_incident(
            ReconciliationIncident(
                id=uuid4(),
                kind=kind,
                order_id=order.id,
                description=description,
                opened_at=self._clock(),
            )
        )
