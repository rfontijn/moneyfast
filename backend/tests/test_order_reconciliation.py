"""Read-only REST order reconciliation through the LiveTradingLedger.

Fake readers only: no network and never a live account. Ledger tests use the isolated
PostgreSQL schema from ``test_live_ledger`` and are skipped without ``TEST_DATABASE_URL``.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, NoReturn
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from test_live_ledger import (
    NOW,
    D,
    Sessions,
    armed,
    rest_fill,
    snapshot,
    terms,
)
from test_live_ledger import live_database as isolated_live_database

from app.infrastructure.persistence.live_records import (
    LiveFillRecord,
    LiveIncidentRecord,
    LiveOrderRecord,
    LivePositionRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading.exchange import (
    ExchangeOrderRead,
    ExchangeOrderView,
    PayloadDefect,
    ReadOutcome,
)
from app.live_trading.models import (
    ExchangeStatus,
    FillSource,
    IncidentType,
    LiveAllocationPolicy,
    LiveFill,
    LiveOrder,
    OrderRole,
    OrderSnapshot,
    OrderStatus,
    ReconciliationIncident,
    TradingStatus,
)
from app.live_trading.reconciliation import (
    MAX_READS,
    OrderReconciler,
    ReconciliationOutcome,
    ReconciliationReport,
)
from app.live_trading.service import LiveLedgerError, LiveTradingLedger

live_database = isolated_live_database
Outcome = ReconciliationOutcome
ALLOWED = {
    "orders_requiring_reconciliation",
    "apply_order_snapshot",
    "record_fill",
    "open_incident",
}


class SteppingClock:
    """Advances by ``step`` on every reading; a zero step keeps the time fixed."""

    def __init__(self) -> None:
        self.now = NOW
        self.step = timedelta(0)

    def __call__(self) -> datetime:
        self.now += self.step
        return self.now


class FakeReader:
    """Returns scripted reads in call order and records every lookup."""

    def __init__(
        self, *reads: ExchangeOrderRead | Exception, clock: SteppingClock | None = None
    ) -> None:
        self.reads = list(reads)
        self.calls: list[tuple[str, str | None, UUID | None]] = []
        self._clock = clock

    async def get_order(
        self,
        market: str,
        *,
        exchange_order_id: str | None = None,
        client_order_id: UUID | None = None,
    ) -> ExchangeOrderRead:
        self.calls.append((market, exchange_order_id, client_order_id))
        if self._clock is not None:
            # Simulated request latency: the response arrives after the clock moved on.
            self._clock.now += timedelta(seconds=10)
        item = self.reads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeLedger:
    """In-memory ledger offering only the permitted operations; records each call."""

    def __init__(self, *orders: LiveOrder, reject_fills: bool = False) -> None:
        self.orders = list(orders)
        self.reject_fills = reject_fills
        self.calls: list[tuple[str, Any]] = []

    async def orders_requiring_reconciliation(self) -> list[LiveOrder]:
        return list(self.orders)

    async def apply_order_snapshot(self, snapshot: OrderSnapshot) -> None:
        self.calls.append(("snapshot", snapshot))

    async def record_fill(self, fill: LiveFill, now: datetime) -> None:
        if self.reject_fills:
            raise LiveLedgerError("fill does not belong to a known ScalpAI order")
        self.calls.append(("fill", fill))

    async def open_incident(self, incident: ReconciliationIncident) -> ReconciliationIncident:
        self.calls.append(("incident", incident))
        return incident

    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"the reconciler used a forbidden ledger operation: {name}")


class SpyLedger:
    """Delegates only the permitted operations to the real ledger and fails on any other."""

    def __init__(self, ledger: LiveTradingLedger) -> None:
        self.ledger = ledger
        self.calls: list[str] = []
        self.snapshots: list[OrderSnapshot] = []
        self.fill_times: list[datetime] = []

    async def orders_requiring_reconciliation(self) -> list[LiveOrder]:
        self.calls.append("orders_requiring_reconciliation")
        return await self.ledger.orders_requiring_reconciliation()

    async def apply_order_snapshot(self, snapshot: OrderSnapshot) -> None:
        self.calls.append("apply_order_snapshot")
        self.snapshots.append(snapshot)
        await self.ledger.apply_order_snapshot(snapshot)

    async def record_fill(self, fill: LiveFill, now: datetime) -> None:
        self.calls.append("record_fill")
        self.fill_times.append(now)
        await self.ledger.record_fill(fill, now)

    async def open_incident(self, incident: ReconciliationIncident) -> ReconciliationIncident:
        self.calls.append("open_incident")
        return await self.ledger.open_incident(incident)

    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"the reconciler used a forbidden ledger operation: {name}")


def local_order(*, linked: bool = True, status: OrderStatus = OrderStatus.OPEN) -> LiveOrder:
    return LiveOrder(
        id=uuid4(),
        client_order_id=uuid4(),
        market="BTC-EUR",
        exchange_order_id="order-1" if linked else None,
        role=OrderRole.ENTRY,
        side="buy",
        order_type="limit",
        time_in_force="FOK",
        amount=D("1"),
        limit_price=D("60"),
        approval_hash=uuid4().hex * 2,
        status=status,
        created_at=NOW,
        updated_at=NOW,
    )


def order_fill(
    fill_id: str = "fill-1",
    amount: str = "1",
    *,
    fee: str | None = None,
    exchange_id: str = "order-1",
) -> LiveFill:
    """A REST order fill; settled exactly when a EUR fee is given."""
    return LiveFill(
        market="BTC-EUR",
        exchange_order_id=exchange_id,
        fill_id=fill_id,
        amount=D(amount),
        price=D("60"),
        taker=True,
        settled=fee is not None,
        fee=D(fee) if fee is not None else None,
        fee_currency="EUR" if fee is not None else None,
        source=FillSource.REST_ORDER,
        executed_at=NOW,
    )


def view(
    order: LiveOrder,
    status: ExchangeStatus,
    *fills: LiveFill,
    exchange_id: str = "order-1",
) -> ExchangeOrderView:
    filled = sum((fill.amount for fill in fills), D("0"))
    return ExchangeOrderView(
        market=order.market,
        exchange_order_id=exchange_id,
        client_order_id=order.client_order_id,
        side=order.side,
        order_type=order.order_type,
        time_in_force=order.time_in_force,
        status=status,
        amount=order.amount,
        filled_amount=filled,
        amount_remaining=order.amount - filled,
        fee_paid=sum((fill.fee or D("0") for fill in fills), D("0")),
        fee_currency="EUR",
        fills=fills,
    )


def found(order_view: ExchangeOrderView) -> ExchangeOrderRead:
    return ExchangeOrderRead(outcome=ReadOutcome.FOUND, order=order_view)


def outcome_only(outcome: ReadOutcome, defect: PayloadDefect | None = None) -> ExchangeOrderRead:
    return ExchangeOrderRead(outcome=outcome, defect=defect)


def outcomes(report: ReconciliationReport) -> list[tuple[UUID, Outcome]]:
    return [(result.order_id, result.outcome) for result in report.results]


def call_names(ledger: FakeLedger) -> list[str]:
    return [name for name, _ in ledger.calls]


# Control flow with in-memory fakes.


@pytest.mark.asyncio
async def test_rate_limit_stops_the_cycle_and_skips_remaining_orders() -> None:
    first, second, third = local_order(), local_order(), local_order()
    ledger = FakeLedger(first, second, third)
    reader = FakeReader(outcome_only(ReadOutcome.NOT_FOUND), outcome_only(ReadOutcome.RATE_LIMITED))
    report = await OrderReconciler(ledger, reader, SteppingClock()).run_cycle()
    assert outcomes(report) == [(first.id, Outcome.NOT_FOUND), (second.id, Outcome.RATE_LIMITED)]
    assert report.skipped == (third.id,)
    assert len(reader.calls) == 2
    assert ledger.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read", "expected"),
    [
        (outcome_only(ReadOutcome.NOT_FOUND), Outcome.NOT_FOUND),
        (outcome_only(ReadOutcome.UNAVAILABLE), Outcome.UNAVAILABLE),
        (
            outcome_only(ReadOutcome.INVALID_PAYLOAD, PayloadDefect.IDENTITY),
            Outcome.UNAVAILABLE,
        ),
        (ValueError("invalid exchange order ID"), Outcome.UNAVAILABLE),
    ],
)
async def test_unverified_reads_never_mutate_the_ledger(
    read: ExchangeOrderRead | Exception, expected: Outcome
) -> None:
    for order in (local_order(), local_order(linked=False, status=OrderStatus.UNKNOWN)):
        ledger = FakeLedger(order)
        report = await OrderReconciler(ledger, FakeReader(read), SteppingClock()).run_cycle()
        assert outcomes(report) == [(order.id, expected)]
        assert ledger.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("defect", "kind"),
    [
        (PayloadDefect.FILL, IncidentType.FILL_CONFLICT),
        (PayloadDefect.ORDER, IncidentType.ORDER_CONFLICT),
    ],
)
async def test_verified_invalid_payload_opens_an_incident_without_booking(
    defect: PayloadDefect, kind: IncidentType
) -> None:
    order = local_order()
    ledger = FakeLedger(order)
    reader = FakeReader(outcome_only(ReadOutcome.INVALID_PAYLOAD, defect))
    report = await OrderReconciler(ledger, reader, SteppingClock()).run_cycle()
    assert outcomes(report) == [(order.id, Outcome.CONFLICT)]
    ((name, incident),) = ledger.calls
    assert name == "incident"
    assert (incident.kind, incident.order_id, incident.opened_at) == (kind, order.id, NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"side": "sell"},
        {"order_type": "market"},
        {"time_in_force": "GTC"},
        {"time_in_force": None},
        {"client_order_id": uuid4()},
    ],
)
async def test_differing_order_terms_open_an_order_conflict_only(changes: dict[str, Any]) -> None:
    order = local_order()
    ledger = FakeLedger(order)
    differing = view(order, ExchangeStatus.FILLED, order_fill(fee="0.06")).model_copy(
        update=changes
    )
    reader = FakeReader(found(differing))
    report = await OrderReconciler(ledger, reader, SteppingClock()).run_cycle()
    assert outcomes(report) == [(order.id, Outcome.CONFLICT)]
    ((name, incident),) = ledger.calls
    assert (name, incident.kind) == ("incident", IncidentType.ORDER_CONFLICT)


@pytest.mark.asyncio
async def test_unlinked_order_is_linked_by_client_id_and_reread_by_exchange_id() -> None:
    clock = SteppingClock()
    order = local_order(linked=False, status=OrderStatus.UNKNOWN)
    ledger = FakeLedger(order)
    current = view(order, ExchangeStatus.NEW)
    reader = FakeReader(found(current), found(current), clock=clock)
    report = await OrderReconciler(ledger, reader, clock).run_cycle()
    assert outcomes(report) == [(order.id, Outcome.RECONCILED)]
    assert reader.calls == [
        ("BTC-EUR", None, order.client_order_id),
        ("BTC-EUR", "order-1", None),
    ]
    assert call_names(ledger) == ["snapshot", "snapshot"]
    # Observation times are read before each request is sent, never on receipt.
    observed = [snapshot.observed_at for _, snapshot in ledger.calls]
    assert observed == [NOW, NOW + timedelta(seconds=10)]


@pytest.mark.asyncio
async def test_growing_fills_are_booked_but_never_certified_by_a_snapshot() -> None:
    order = local_order()
    ledger = FakeLedger(order)
    fills = [order_fill(f"fill-{index}", "0.2", fee="0") for index in range(MAX_READS)]
    reader = FakeReader(
        *(
            found(view(order, ExchangeStatus.PARTIALLY_FILLED, *fills[: index + 1]))
            for index in range(MAX_READS)
        )
    )
    report = await OrderReconciler(ledger, reader, SteppingClock()).run_cycle()
    assert outcomes(report) == [(order.id, Outcome.UNSTABLE)]
    assert len(reader.calls) == MAX_READS
    assert ledger.calls == [("fill", fill) for fill in fills]


@pytest.mark.asyncio
async def test_ledger_rejection_is_reported_and_the_cycle_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = local_order(), local_order()
    ledger = FakeLedger(first, second, reject_fills=True)
    reader = FakeReader(
        found(view(first, ExchangeStatus.FILLED, order_fill(fee="0.06"))),
        outcome_only(ReadOutcome.NOT_FOUND),
    )
    with caplog.at_level(logging.WARNING):
        report = await OrderReconciler(ledger, reader, SteppingClock()).run_cycle()
    assert outcomes(report) == [
        (first.id, Outcome.LEDGER_REJECTED),
        (second.id, Outcome.NOT_FOUND),
    ]
    assert "rejected by the ledger" in caplog.text


# Ledger integration on the isolated PostgreSQL schema.


async def link(
    ledger: LiveTradingLedger,
    order: LiveOrder,
    exchange_id: str,
    status: ExchangeStatus,
    filled: str = "0",
    *,
    fee: str | None = None,
    at: datetime = NOW,
) -> None:
    await ledger.apply_order_snapshot(
        OrderSnapshot(
            order_id=order.id,
            client_order_id=order.client_order_id,
            market=order.market,
            exchange_order_id=exchange_id,
            status=status,
            filled_amount=D(filled),
            amount_remaining=order.amount - D(filled),
            fee_paid=D(fee) if fee is not None else None,
            fee_currency="EUR" if fee is not None else None,
            observed_at=at,
        )
    )


async def reservation(sessions: Sessions, order: LiveOrder) -> tuple[str, Any]:
    async with sessions() as session:
        record = await session.get_one(LiveReservationRecord, order.id)
        return record.status, record.reserved_quote


async def incident_kinds(sessions: Sessions) -> list[str]:
    async with sessions() as session:
        return [item.kind for item in await session.scalars(select(LiveIncidentRecord))]


@pytest.mark.asyncio
async def test_filled_fok_entry_reconciles_in_one_cycle(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    filled = view(order, ExchangeStatus.FILLED, order_fill(fee="0.06"))
    reader = FakeReader(found(filled), found(filled))
    spy = SpyLedger(ledger)

    report = await OrderReconciler(spy, reader, lambda: NOW).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.RECONCILED)]
    assert set(spy.calls) <= ALLOWED
    assert reader.calls[0] == ("BTC-EUR", None, order.client_order_id)
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        position = await session.get_one(LivePositionRecord, order.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert (stored.status, stored.totals_pending, stored.exchange_order_id) == (
            "filled",
            False,
            "order-1",
        )
        assert (position.net_base, position.cost_quote) == (D("1"), D("60.06"))
        # Linking an unbooked filled order first is expected to flag ORDER_TOTALS;
        # an unprotected filled entry is flagged for protection as in TASK-025B.
        assert {IncidentType.ORDER_TOTALS, IncidentType.PROTECTION} <= set(state.block_reasons)
        assert state.status == "blocked"
    assert await reservation(live_database, order) == ("converted", D("0"))


@pytest.mark.asyncio
async def test_new_fill_on_terminal_order_is_certified_only_by_a_later_read(
    live_database: Sessions,
) -> None:
    clock = SteppingClock()
    ledger = await armed(live_database, clock)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    # The exchange already reported a terminal order whose fill is not booked yet.
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.06", currency="EUR")
    filled = view(order, ExchangeStatus.FILLED, order_fill(fee="0.06"))
    reader = FakeReader(found(filled), found(filled))
    spy = SpyLedger(ledger)
    clock.step = timedelta(seconds=1)

    report = await OrderReconciler(spy, reader, clock).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.RECONCILED)]
    assert set(spy.calls) <= ALLOWED
    assert len(reader.calls) == 2
    (booked_at,) = spy.fill_times
    (certified,) = spy.snapshots
    assert certified.observed_at > booked_at
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        assert (stored.status, stored.totals_pending) == ("filled", False)
        assert stored.updated_at == certified.observed_at


@pytest.mark.asyncio
async def test_fill_appearing_between_reads_raises_no_false_totals_incident(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    first = order_fill("fill-a", "0.5", fee="0.03")
    second = order_fill("fill-b", "0.5", fee="0.03")
    complete = view(order, ExchangeStatus.FILLED, first, second)
    reader = FakeReader(
        found(view(order, ExchangeStatus.PARTIALLY_FILLED, first)),
        found(complete),
        found(complete),
    )

    report = await OrderReconciler(SpyLedger(ledger), reader, lambda: NOW).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.RECONCILED)]
    assert len(reader.calls) == 3
    assert IncidentType.ORDER_TOTALS not in await incident_kinds(live_database)
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        assert (stored.status, stored.totals_pending) == ("filled", False)


@pytest.mark.asyncio
async def test_unstable_fills_leave_the_order_status_unchanged(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    fills = [order_fill(f"fill-{index}", "0.2", fee="0") for index in range(MAX_READS)]
    reader = FakeReader(
        *(
            found(view(order, ExchangeStatus.PARTIALLY_FILLED, *fills[: index + 1]))
            for index in range(MAX_READS)
        )
    )
    spy = SpyLedger(ledger)

    report = await OrderReconciler(spy, reader, lambda: NOW).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.UNSTABLE)]
    assert spy.snapshots == []
    assert "open_incident" not in spy.calls
    kinds = await incident_kinds(live_database)
    assert IncidentType.ORDER_TOTALS not in kinds
    assert IncidentType.ORDER_CONFLICT not in kinds
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        booked = list(await session.scalars(select(LiveFillRecord)))
        assert (stored.status, stored.totals_pending) == ("open", False)
        assert len(booked) == MAX_READS


@pytest.mark.asyncio
async def test_unknown_order_is_linked_by_client_order_id(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await ledger.mark_unknown(order.id, NOW)
    current = view(order, ExchangeStatus.NEW)
    reader = FakeReader(found(current), found(current))

    report = await OrderReconciler(SpyLedger(ledger), reader, lambda: NOW).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.RECONCILED)]
    assert reader.calls == [
        ("BTC-EUR", None, order.client_order_id),
        ("BTC-EUR", "order-1", None),
    ]
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        assert (stored.status, stored.exchange_order_id) == ("open", "order-1")


@pytest.mark.asyncio
async def test_not_found_keeps_unknown_order_and_held_reservation(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await ledger.mark_unknown(order.id, NOW)
    reader = FakeReader(outcome_only(ReadOutcome.NOT_FOUND))

    report = await OrderReconciler(SpyLedger(ledger), reader, lambda: NOW).run_cycle()

    assert outcomes(report) == [(order.id, Outcome.NOT_FOUND)]
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        assert (stored.status, stored.exchange_order_id) == ("unknown", None)
    assert await reservation(live_database, order) == ("held", D("60.06"))
    assert await incident_kinds(live_database) == [IncidentType.UNKNOWN_SUBMIT]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [{"side": "sell"}, {"order_type": "market"}, {"time_in_force": "GTC"}],
)
async def test_differing_terms_block_without_booking_or_release(
    live_database: Sessions, changes: dict[str, Any]
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    before = await reservation(live_database, order)
    differing = view(order, ExchangeStatus.FILLED, order_fill(fee="0.06")).model_copy(
        update=changes
    )

    reconciler = OrderReconciler(SpyLedger(ledger), FakeReader(found(differing)), lambda: NOW)
    report = await reconciler.run_cycle()

    assert outcomes(report) == [(order.id, Outcome.CONFLICT)]
    assert await incident_kinds(live_database) == [IncidentType.ORDER_CONFLICT]
    assert await reservation(live_database, order) == before
    async with live_database() as session:
        state = await session.get_one(LiveStateRecord, 1)
        stored = await session.get_one(LiveOrderRecord, order.id)
        assert await session.scalar(select(LiveFillRecord)) is None
        assert state.status == "blocked"
        assert stored.status == "open"


@pytest.mark.asyncio
async def test_conflicting_fill_blocks_and_keeps_the_original_booking(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    await ledger.record_fill(rest_fill(order), NOW)
    before_status, before_quote = await reservation(live_database, order)
    conflicting = view(order, ExchangeStatus.PARTIALLY_FILLED, order_fill("fill-1", "0.5"))
    reader = FakeReader(found(conflicting), found(conflicting))

    await OrderReconciler(SpyLedger(ledger), reader, lambda: NOW).run_cycle()

    assert IncidentType.FILL_CONFLICT in await incident_kinds(live_database)
    after_status, after_quote = await reservation(live_database, order)
    assert after_status != "released"
    assert after_quote >= before_quote
    assert before_status != "released"
    async with live_database() as session:
        state = await session.get_one(LiveStateRecord, 1)
        stored = await session.get_one(LiveOrderRecord, order.id)
        (booked,) = await session.scalars(select(LiveFillRecord))
        assert state.status == "blocked"
        assert stored.totals_pending
        assert booked.amount == D("1")


@pytest.mark.asyncio
async def test_orders_requiring_reconciliation_match_the_criteria(
    live_database: Sessions,
) -> None:
    ledger = LiveTradingLedger(live_database, lambda: NOW)
    await ledger.set_allocation_policy(LiveAllocationPolicy(cap_quote=D("1000")))
    await ledger.set_state(TradingStatus.ARMED)
    names = ["also_prepared", "prepared", "submitting", "unknown", "open", "reconciled"]
    names += ["unsettled", "exchange_terminal", "conflicting", "expired_locally"]
    # Creation times are deliberately not in creation order, to verify the sort.
    orders: dict[str, LiveOrder] = {}
    for index, name in enumerate(names):
        at = NOW + timedelta(seconds=len(names) - index)
        orders[name] = await ledger.reserve_entry(*terms(), at)
    for name in names[2:-1]:
        await ledger.mark_submitting(orders[name].id, orders[name].created_at)

    async def report(name: str, status: ExchangeStatus, filled: str = "0", **kw: Any) -> None:
        order = orders[name]
        await link(ledger, order, f"x-{name}", status, filled, at=order.created_at, **kw)

    async def book(name: str, *, fee: str | None) -> None:
        fill = order_fill(f"fill-{name}", exchange_id=f"x-{name}", fee=fee)
        await ledger.record_fill(fill, orders[name].created_at)

    await report("open", ExchangeStatus.NEW)
    await report("reconciled", ExchangeStatus.NEW)
    await book("reconciled", fee="0.06")
    await report("reconciled", ExchangeStatus.FILLED, "1", fee="0.06")
    await report("unsettled", ExchangeStatus.NEW)
    await book("unsettled", fee=None)
    await report("unsettled", ExchangeStatus.FILLED, "1", fee="0.06")
    await report("exchange_terminal", ExchangeStatus.NEW)
    await report("exchange_terminal", ExchangeStatus.FILLED, "1", fee="0.06")
    await report("conflicting", ExchangeStatus.EXPIRED)
    conflicting = orders["conflicting"]
    later = conflicting.created_at + timedelta(milliseconds=1)
    await link(ledger, conflicting, "x-conflicting", ExchangeStatus.FILLED, "1", fee="0", at=later)
    await ledger.mark_unknown(orders["unknown"].id, orders["unknown"].created_at)
    await ledger.release_expired_entry(orders["expired_locally"].id, NOW + timedelta(minutes=5))

    async with live_database() as session:
        stored = {
            name: await session.get_one(LiveOrderRecord, order.id) for name, order in orders.items()
        }
    expected_state = {
        "also_prepared": ("prepared", None, False),
        "prepared": ("prepared", None, False),
        "submitting": ("submitting", None, False),
        "unknown": ("unknown", None, False),
        "open": ("open", "new", False),
        "reconciled": ("filled", "filled", False),
        "unsettled": ("filled", "filled", False),
        "exchange_terminal": ("open", "filled", True),
        "conflicting": ("expired", "expired", True),
        "expired_locally": ("expired", None, False),
    }
    assert {
        name: (record.status, record.exchange_status, record.totals_pending)
        for name, record in stored.items()
    } == expected_state

    candidates = await ledger.orders_requiring_reconciliation()

    included = ["submitting", "unknown", "open", "unsettled", "exchange_terminal", "conflicting"]
    expected = sorted((orders[name] for name in included), key=lambda o: (o.created_at, o.id))
    assert [order.id for order in candidates] == [order.id for order in expected]
    assert all(isinstance(order, LiveOrder) for order in candidates)
    assert all(order.status != OrderStatus.PREPARED for order in candidates)
