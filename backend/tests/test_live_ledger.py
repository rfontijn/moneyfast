import asyncio
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.infrastructure.persistence.live_records import (
    LiveFillRecord,
    LiveIncidentRecord,
    LiveOrderRecord,
    LivePositionRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading.models import (
    EntryOrderSpec,
    ExchangeStatus,
    FillSource,
    IncidentType,
    LiveAllocationPolicy,
    LiveApproval,
    LiveFill,
    LiveOrder,
    LiveTradingState,
    OrderRole,
    OrderSnapshot,
    OrderStatus,
    TradingStatus,
    TriggerReference,
)
from app.live_trading.rules import (
    can_submit_entry,
    max_entry_cost,
    order_totals_match,
    protection_matches,
    reconcile_fill,
)
from app.live_trading.service import LiveLedgerError, LiveTradingLedger

NOW = datetime(2026, 12, 7, tzinfo=UTC)
D = Decimal
Sessions = async_sessionmaker[AsyncSession]


class Migration(ModuleType):
    def upgrade(self) -> None: ...

    def downgrade(self) -> None: ...


LIVE_MIGRATIONS = ("0008_live_ledger.py", "0009_live_execution.py", "0010_live_operator.py")
OPERATOR_ID = 7


def load_migration(name: str) -> Migration:
    path = Path(__file__).parents[1] / "migrations" / "versions" / name
    spec = spec_from_file_location(f"migration_{name[:4]}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("live migration module could not be loaded")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(Migration, module)


def live_migration() -> list[Migration]:
    """The live ledger migrations, in upgrade order."""
    return [load_migration(name) for name in LIVE_MIGRATIONS]


def terms(market: str = "BTC-EUR") -> tuple[LiveApproval, EntryOrderSpec]:
    return (
        LiveApproval(
            proposal_hash=uuid4().hex * 2,
            approved_by="operator",
            operator_id=OPERATOR_ID,
            market=market,
            amount=D("1"),
            max_limit_price=D("60"),
            max_total_cost=D("61"),
            stop_trigger=D("50"),
            trigger_reference=TriggerReference.LAST_TRADE,
            take_profit=D("70"),
            risk_binding_hash="0" * 64,
            risk_evaluated_at=NOW,
            max_protect_base=D("1"),
            protection_deadline=NOW + timedelta(minutes=30),
            expires_at=NOW + timedelta(minutes=2),
            approved_at=NOW,
        ),
        EntryOrderSpec(
            id=uuid4(),
            client_order_id=uuid4(),
            market=market,
            amount=D("1"),
            limit_price=D("60"),
            max_taker_fee_rate=D("0.001"),
        ),
    )


def test_entry_cost_rounds_up_independently_of_ambient_context() -> None:
    _, spec = terms()
    spec = spec.model_copy(update={"limit_price": D("55.555555555555555555")})
    with localcontext() as ctx:
        ctx.prec = 2
        assert max_entry_cost(spec) == D("55.62")


def test_entry_gate_requires_armed_state_unexpired_approval_and_remaining_cap() -> None:
    approval, spec = terms()
    policy = LiveAllocationPolicy(cap_quote=D("100"))
    armed_state = LiveTradingState(status=TradingStatus.ARMED)

    def allowed(state: LiveTradingState, at: datetime, allocated: str) -> bool:
        return can_submit_entry(state, policy, (), approval, at, spec=spec, allocated=D(allocated))

    assert allowed(armed_state, NOW, "39.94")
    assert not allowed(armed_state, NOW, "39.95")
    assert not allowed(LiveTradingState(), NOW, "0")
    assert not allowed(armed_state, approval.expires_at, "0")


@pytest.mark.parametrize(("field", "value"), [("order_type", "market"), ("time_in_force", "GTC")])
def test_only_limit_fok_entries_are_valid(field: str, value: str) -> None:
    _, spec = terms()
    with pytest.raises(ValidationError):
        EntryOrderSpec.model_validate({**spec.model_dump(), field: value})


@pytest.mark.parametrize("amounts", [(), (D("1"), D("1")), (D("0.9"),)])
def test_protection_requires_exactly_one_stop_for_net_position(
    amounts: tuple[Decimal, ...],
) -> None:
    assert not protection_matches(D("1"), amounts)
    assert protection_matches(D("1"), (D("1"),))


def test_fill_settlement_changes_only_fee_and_never_downgrades() -> None:
    fill = LiveFill(
        market="BTC-EUR",
        exchange_order_id="order-1",
        fill_id="fill-1",
        amount=D("1"),
        price=D("60"),
        settled=False,
        taker=True,
        source=FillSource.REST_TRADES,
        executed_at=NOW,
    )
    fee = {"settled": True, "fee": D("0.01"), "fee_currency": "EUR"}
    incoming = fill.model_copy(update={**fee, "source": FillSource.REST_ORDER})
    booked = reconcile_fill(fill, incoming).write
    assert booked == fill.model_copy(update=fee)
    assert reconcile_fill(booked, fill).write is None
    assert reconcile_fill(fill, fill.model_copy(update={"amount": D("0.5")})).incident == (
        IncidentType.FILL_CONFLICT
    )


@pytest_asyncio.fixture
async def live_database() -> AsyncIterator[Sessions]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_live_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    migrations = live_migration()

    def migrate(connection: Connection, *, upgrade: bool) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            if upgrade:
                for migration in migrations:
                    migration.upgrade()
            else:
                for migration in reversed(migrations):
                    migration.downgrade()

    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE previous_table (id integer)"))
            await connection.run_sync(lambda sync: migrate(sync, upgrade=True))
        yield async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            # Rejected orders cannot be represented before 0009, which refuses to downgrade.
            await connection.execute(text("TRUNCATE live_orders, live_approvals CASCADE"))
            await connection.run_sync(lambda sync: migrate(sync, upgrade=False))
            tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
            assert tables == ["previous_table"]
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


def fixed_clock() -> datetime:
    return NOW


class ManualClock:
    """Returns the set time, or the next scripted reading while any remain."""

    def __init__(self) -> None:
        self.now = NOW
        self.readings: list[datetime] = []

    def __call__(self) -> datetime:
        if self.readings:
            self.now = self.readings.pop(0)
        return self.now

    def set(self, now: datetime) -> None:
        self.now = now


async def after_lock_wait[T](
    sessions: Sessions, operation: Coroutine[Any, Any, T], during_wait: Callable[[], None]
) -> T:
    """Run the operation while a competing transaction holds the ledger lock."""
    waiting_locks = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    async with sessions() as blocker, blocker.begin():
        await blocker.execute(select(LiveStateRecord).with_for_update())
        task = asyncio.create_task(operation)
        async with sessions() as monitor:
            for _ in range(500):
                if await monitor.scalar(waiting_locks):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the operation never waited for the ledger lock")
        assert not task.done()
        during_wait()
    return await task


async def armed(
    sessions: Sessions, clock: Callable[[], datetime] = fixed_clock
) -> LiveTradingLedger:
    ledger = LiveTradingLedger(sessions, clock)
    await ledger.set_allocation_policy(LiveAllocationPolicy(cap_quote=D("100")))
    await ledger.set_state(TradingStatus.ARMED)
    return ledger


async def snapshot(
    ledger: LiveTradingLedger,
    order: LiveOrder,
    status: ExchangeStatus,
    filled: str = "0",
    *,
    fee: str | None = None,
    currency: str | None = None,
    at: datetime = NOW,
) -> None:
    await ledger.apply_order_snapshot(
        OrderSnapshot(
            order_id=order.id,
            client_order_id=order.client_order_id,
            market=order.market,
            exchange_order_id="stop-1" if order.role == OrderRole.PROTECTIVE_STOP else "order-1",
            status=status,
            filled_amount=D(filled),
            amount_remaining=order.amount - D(filled),
            fee_paid=D(fee) if fee is not None else None,
            fee_currency=currency,
            observed_at=at,
        )
    )


def rest_fill(order: LiveOrder, *, amount: str = "1") -> LiveFill:
    return LiveFill(
        market=order.market,
        exchange_order_id="order-1",
        fill_id="fill-1",
        amount=D(amount),
        price=D("60"),
        settled=False,
        taker=True,
        source=FillSource.REST_TRADES,
        executed_at=NOW,
    )


@pytest.mark.asyncio
async def test_disabled_by_default_and_concurrent_entries_cannot_exceed_cap(
    live_database: Sessions,
) -> None:
    async with live_database() as session:
        state = await session.get_one(LiveStateRecord, 1)
        assert state.status == "disabled"
    ledger = await armed(live_database)
    barrier = asyncio.Barrier(2)

    async def reserve(market: str) -> LiveOrder:
        approval, spec = terms(market)
        await barrier.wait()
        return await ledger.reserve_entry(approval, spec, NOW)

    first, second = await asyncio.gather(
        reserve("BTC-EUR"), reserve("ETH-EUR"), return_exceptions=True
    )
    assert sum(isinstance(result, LiveOrder) for result in (first, second)) == 1
    assert sum(isinstance(result, LiveLedgerError) for result in (first, second)) == 1
    async with live_database() as session:
        reservations = list(await session.scalars(select(LiveReservationRecord)))
        assert [item.reserved_quote for item in reservations] == [D("60.06")]


@pytest.mark.asyncio
async def test_rest_settlement_idempotency_market_identity_and_incident(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    first = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(first.id, NOW)
    await snapshot(ledger, first, ExchangeStatus.EXPIRED)

    approval, spec = terms("ETH-EUR")
    second = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(second.id, NOW)
    await snapshot(ledger, second, ExchangeStatus.NEW)
    fill = rest_fill(second)
    await ledger.record_fill(fill.model_copy(update={"source": FillSource.WS_FILL}), NOW)
    async with live_database() as session:
        assert await session.scalar(select(LiveFillRecord)) is None
        empty = await session.get_one(LiveReservationRecord, first.id)
        assert (empty.status, empty.reserved_quote) == ("released", D("0"))
        assert await session.get(LivePositionRecord, first.id) is None

    await ledger.record_fill(fill, NOW)
    await ledger.record_fill(fill, NOW)
    async with live_database() as session:
        pending = await session.get_one(LiveReservationRecord, second.id)
        assert pending.reserved_quote == D("0.06")
    settled = fill.model_copy(update={"settled": True, "fee": D("0.001"), "fee_currency": "ETH"})
    await ledger.record_fill(settled, NOW)
    await ledger.record_fill(fill, NOW)
    await snapshot(ledger, second, ExchangeStatus.FILLED, "1", fee="0.001", currency="ETH")
    await ledger.record_fill(fill.model_copy(update={"price": D("59")}), NOW)
    async with live_database() as session:
        assert len(list(await session.scalars(select(LiveFillRecord)))) == 1
        position = await session.get_one(LivePositionRecord, second.id)
        assert (position.net_base, position.cost_quote) == (D("0.999"), D("60"))
        assert position.status == "needs_review"
        assert (await session.get_one(LiveOrderRecord, second.id)).totals_pending
        reservation = await session.get_one(LiveReservationRecord, second.id)
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
        state = await session.get_one(LiveStateRecord, 1)
        assert state.status == "blocked"
        assert set(state.block_reasons) == {"fill_conflict", "protection"}


@pytest.mark.asyncio
async def test_unknown_submission_holds_budget_and_never_allows_resubmission(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    order = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(order.id, NOW)
    await ledger.mark_unknown(order.id, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.mark_submitting(order.id, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.set_state(TradingStatus.ARMED)
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        assert (reservation.status, reservation.reserved_quote) == ("held", D("60.06"))
        incident = (await session.scalars(select(LiveIncidentRecord))).one()
        assert incident.kind == IncidentType.UNKNOWN_SUBMIT
    with pytest.raises(ValidationError):
        await ledger.resolve_incident(incident.id, " ", NOW)
    await ledger.resolve_incident(incident.id, "Operator reviewed the outcome", NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.set_state(TradingStatus.ARMED)


@pytest.mark.asyncio
async def test_terminal_fee_settlement_requires_fresh_reconciled_totals(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.01", currency="EUR")
    fill = rest_fill(order)
    await ledger.record_fill(fill, NOW)
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.01", currency="EUR")
    settlement = fill.model_copy(update={"settled": True, "fee": D("0.02"), "fee_currency": "EUR"})
    later = NOW + timedelta(seconds=1)
    await ledger.record_fill(settlement, later)
    # Observed before the settlement was processed, so it cannot certify the new fee.
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.02", currency="EUR")
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.04"))
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.01", currency="EUR", at=later)
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.04"))
        assert IncidentType.ORDER_TOTALS in state.block_reasons
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0.02", currency="EUR", at=later)
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        position = await session.get_one(LivePositionRecord, order.id)
        assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))
        assert (position.net_base, position.cost_quote) == (D("1"), D("60.02"))


@pytest.mark.asyncio
async def test_conflicting_terminal_snapshot_reholds_released_budget(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.EXPIRED)
    later = NOW + timedelta(seconds=1)
    await snapshot(ledger, order, ExchangeStatus.FILLED, "1", fee="0", at=later)
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        reservation = await session.get_one(LiveReservationRecord, order.id)
        incident = (await session.scalars(select(LiveIncidentRecord))).one()
        assert stored.totals_pending
        assert (reservation.status, reservation.reserved_quote) == ("held", D("60.06"))
    await ledger.resolve_incident(incident.id, "Operator acknowledged the conflict", later)
    with pytest.raises(LiveLedgerError):
        await ledger.set_state(TradingStatus.ARMED)
    await snapshot(ledger, order, ExchangeStatus.EXPIRED, at=later + timedelta(seconds=1))
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        assert (reservation.status, reservation.reserved_quote) == ("released", D("0"))
    await ledger.set_state(TradingStatus.ARMED)


@pytest.mark.parametrize("fee", ["0.005", "0.01", "0.02"])
def test_known_fees_are_a_lower_bound_before_all_fills_settle(fee: str) -> None:
    approval, spec = terms()
    settled = LiveFill(
        market=spec.market,
        exchange_order_id="order-1",
        fill_id="first",
        amount=D("0.25"),
        price=D("60"),
        taker=True,
        settled=True,
        fee=D("0.01"),
        fee_currency="EUR",
        source=FillSource.REST_TRADES,
        executed_at=NOW,
    )
    pending = settled.model_copy(
        update={"fill_id": "second", "settled": False, "fee": None, "fee_currency": None}
    )
    reported = OrderSnapshot(
        order_id=spec.id,
        client_order_id=spec.client_order_id,
        market=approval.market,
        exchange_order_id="order-1",
        status=ExchangeStatus.CANCELED,
        filled_amount=D("0.5"),
        amount_remaining=D("0.5"),
        fee_paid=D(fee),
        fee_currency="EUR",
        observed_at=NOW,
    )
    assert order_totals_match(D("1"), [settled, pending], reported) == (D(fee) >= D("0.01"))
    both_settled = pending.model_copy(
        update={"settled": True, "fee": D("0"), "fee_currency": "EUR"}
    )
    assert order_totals_match(D("1"), [settled, both_settled], reported) == (D(fee) == D("0.01"))
    # A positive fee without a supported currency is never a consistent total.
    unsettled = [pending, pending.model_copy(update={"fill_id": "third"})]
    assert order_totals_match(D("1"), unsettled, reported)
    for currency in (None, "USD"):
        unsupported = reported.model_copy(update={"fee_currency": currency})
        assert not order_totals_match(D("1"), unsettled, unsupported)


def test_zero_fee_settlement_still_fixes_fee_currency() -> None:
    _, spec = terms()
    settled = LiveFill(
        market=spec.market,
        exchange_order_id="order-1",
        fill_id="first",
        amount=D("0.25"),
        price=D("60"),
        taker=True,
        settled=True,
        fee=D("0"),
        fee_currency="EUR",
        source=FillSource.REST_TRADES,
        executed_at=NOW,
    )
    pending = settled.model_copy(
        update={"fill_id": "second", "settled": False, "fee": None, "fee_currency": None}
    )
    reported = OrderSnapshot(
        order_id=spec.id,
        client_order_id=spec.client_order_id,
        market=spec.market,
        exchange_order_id="order-1",
        status=ExchangeStatus.CANCELED,
        filled_amount=D("0.5"),
        amount_remaining=D("0.5"),
        fee_paid=D("0.01"),
        fee_currency="BTC",
        observed_at=NOW,
    )
    assert not order_totals_match(D("1"), [settled, pending], reported)
    assert order_totals_match(
        D("1"), [settled, pending], reported.model_copy(update={"fee_currency": "EUR"})
    )


@pytest.mark.asyncio
async def test_partial_settlement_fee_mismatch_holds_terminal_partial_entry(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    settled = rest_fill(order, amount="0.25").model_copy(
        update={"settled": True, "fee": D("0.01"), "fee_currency": "EUR"}
    )
    await ledger.record_fill(settled, NOW)
    await ledger.record_fill(
        rest_fill(order, amount="0.25").model_copy(update={"fill_id": "fill-2"}), NOW
    )
    await snapshot(ledger, order, ExchangeStatus.CANCELED, "0.5", fee="0.005", currency="EUR")
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert reservation.status == "held"
        assert reservation.reserved_quote == D("30.05")
        assert IncidentType.ORDER_TOTALS in state.block_reasons


@pytest.mark.asyncio
@pytest.mark.parametrize("submitted", [False, True])
async def test_only_expired_prepared_entry_can_release_its_reservation(
    live_database: Sessions, submitted: bool
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    order = await ledger.reserve_entry(approval, spec, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.release_expired_entry(order.id, approval.expires_at - timedelta(seconds=1))
    if submitted:
        await ledger.mark_submitting(order.id, NOW)
        with pytest.raises(LiveLedgerError):
            await ledger.release_expired_entry(order.id, approval.expires_at)
    else:
        await ledger.release_expired_entry(order.id, approval.expires_at)
    async with live_database() as session:
        reservation = await session.get_one(LiveReservationRecord, order.id)
        assert reservation.status == ("active" if submitted else "released")
        assert reservation.reserved_quote == (D("60.06") if submitted else D("0"))
    if not submitted:
        with pytest.raises(LiveLedgerError):
            await ledger.mark_submitting(order.id, approval.expires_at)
        new_approval, new_spec = terms()
        new_approval = new_approval.model_copy(
            update={
                "approved_at": approval.expires_at,
                "expires_at": approval.expires_at + timedelta(minutes=5),
            }
        )
        await ledger.reserve_entry(new_approval, new_spec, approval.expires_at)
        # A locally released entry was never sent, so no exchange order may claim it.
        await snapshot(ledger, order, ExchangeStatus.EXPIRED, at=approval.expires_at)
        with pytest.raises(LiveLedgerError):
            await ledger.record_fill(rest_fill(order), approval.expires_at)
        async with live_database() as session:
            stored = await session.get_one(LiveOrderRecord, order.id)
            state = await session.get_one(LiveStateRecord, 1)
            assert (stored.exchange_order_id, stored.exchange_status) == (None, None)
            assert IncidentType.ORDER_CONFLICT in state.block_reasons
            reservation = await session.get_one(LiveReservationRecord, order.id)
            assert (reservation.status, reservation.reserved_quote) == ("released", D("0"))


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["EUR", "USD"])
async def test_cancelled_partial_entry_converts_cost_or_holds_if_fee_unknown(
    live_database: Sessions, currency: str
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    order = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    fill = rest_fill(order, amount="0.5").model_copy(
        update={"settled": True, "fee": D("0.01"), "fee_currency": currency}
    )
    await ledger.record_fill(fill, NOW)
    await snapshot(ledger, order, ExchangeStatus.CANCELED, "0.5", fee="0.01", currency=currency)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, order.id)
        reservation = await session.get_one(LiveReservationRecord, order.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert state.status == "blocked"
        if currency == "EUR":
            assert position.cost_quote == D("30.01")
            assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))
        else:
            assert "fee_currency" in state.block_reasons
            assert (reservation.status, reservation.reserved_quote) == ("held", D("30.06"))


async def protected_position(
    sessions: Sessions, clock: Callable[[], datetime] = fixed_clock
) -> tuple[LiveTradingLedger, LiveOrder, LiveOrder]:
    ledger = await armed(sessions, clock)
    approval, spec = terms()
    entry = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(entry.id, NOW)
    await snapshot(ledger, entry, ExchangeStatus.NEW)
    entry_fill = rest_fill(entry).model_copy(
        update={"settled": True, "fee": D("0"), "fee_currency": "EUR"}
    )
    await ledger.record_fill(entry_fill, NOW)
    await snapshot(ledger, entry, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    stop = LiveOrder(
        id=uuid4(),
        client_order_id=uuid4(),
        market=entry.market,
        role=OrderRole.PROTECTIVE_STOP,
        side="sell",
        order_type="stop_loss",
        trigger_price=approval.stop_trigger,
        trigger_reference=approval.trigger_reference,
        amount=D("1"),
        entry_id=entry.id,
        status=OrderStatus.PREPARED,
        created_at=NOW,
        updated_at=NOW,
    )
    await ledger.register_protective_stop(stop, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.register_protective_stop(stop, NOW)
    await ledger.mark_submitting(stop.id, NOW)
    await snapshot(ledger, stop, ExchangeStatus.AWAITING_TRIGGER)
    return ledger, entry, stop


async def close_position(
    sessions: Sessions,
) -> tuple[LiveTradingLedger, LiveOrder, LiveOrder]:
    ledger, entry, stop = await protected_position(sessions)
    await ledger.record_fill(stop_fill("1"), NOW)
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    return ledger, entry, stop


def stop_fill(amount: str) -> LiveFill:
    return LiveFill(
        market="BTC-EUR",
        exchange_order_id="stop-1",
        fill_id="fill-1",
        amount=D(amount),
        price=D("80"),
        taker=True,
        settled=True,
        fee=D("0"),
        fee_currency="EUR",
        source=FillSource.REST_ORDER,
        executed_at=NOW,
    )


@pytest.mark.asyncio
async def test_closed_position_releases_cost_but_sale_profit_does_not_increase_cap(
    live_database: Sessions,
) -> None:
    ledger, entry, _ = await close_position(live_database)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        incidents = list(await session.scalars(select(LiveIncidentRecord)))
        assert position.status == "closed"
    for incident in incidents:
        await ledger.resolve_incident(incident.id, "Operator reconciled the ledger", NOW)
    await ledger.set_state(TradingStatus.ARMED)
    approval, spec = terms()
    approval = approval.model_copy(
        update={"max_total_cost": D("120"), "max_limit_price": D("105"), "take_profit": D("120")}
    )
    spec = spec.model_copy(update={"limit_price": D("105")})
    with pytest.raises(LiveLedgerError):
        await ledger.reserve_entry(approval, spec, NOW)
    await ledger.reserve_entry(*terms(), NOW)


@pytest.mark.asyncio
async def test_conflicting_stop_fill_reopens_closed_position_until_reconciled(
    live_database: Sessions,
) -> None:
    ledger, entry, stop = await close_position(live_database)
    later = NOW + timedelta(seconds=1)
    await ledger.record_fill(stop_fill("0.6"), later)
    async with live_database() as session:
        fill = await session.scalar(
            select(LiveFillRecord).where(LiveFillRecord.exchange_order_id == "stop-1")
        )
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert fill is not None and fill.amount == D("1")
        assert (await session.get_one(LiveOrderRecord, stop.id)).totals_pending
        assert position.status == "needs_review"
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
        assert IncidentType.FILL_CONFLICT in state.block_reasons
        incidents = list(
            await session.scalars(
                select(LiveIncidentRecord).where(LiveIncidentRecord.resolved_at.is_(None))
            )
        )
    for incident in incidents:
        await ledger.resolve_incident(incident.id, "Operator acknowledged the conflict", later)
    with pytest.raises(LiveLedgerError):
        await ledger.set_state(TradingStatus.ARMED)

    # A snapshot observed before the conflict was processed cannot reconcile it.
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert position.status == "needs_review"
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
    with pytest.raises(LiveLedgerError):
        await ledger.set_state(TradingStatus.ARMED)

    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR", at=later)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert position.status == "closed"
        assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))
    await ledger.set_state(TradingStatus.ARMED)


@pytest.mark.asyncio
async def test_snapshot_before_booking_cannot_close_stop_reported_filled_early(
    live_database: Sessions,
) -> None:
    ledger, entry, stop = await protected_position(live_database)
    # The exchange reports the stop filled before its REST fill has been booked.
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    later = NOW + timedelta(seconds=1)
    await ledger.record_fill(stop_fill("1"), later)
    # Observed before the booking, so it cannot certify the booked totals.
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert (await session.get_one(LiveOrderRecord, stop.id)).totals_pending
        assert position.status == "needs_review"
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR", at=later)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert position.status == "closed"
        assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fee", "currency", "covered"),
    [
        ("0.03", "EUR", True),
        ("0", None, True),
        ("0.20", "EUR", False),
        ("0.20", None, False),
        ("0.20", "USD", False),
    ],
)
async def test_reported_quote_fee_above_buffer_holds_cancelled_entry(
    live_database: Sessions, fee: str, currency: str | None, covered: bool
) -> None:
    ledger = await armed(live_database)
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await snapshot(ledger, order, ExchangeStatus.NEW)
    # Unsettled 0.5 x EUR 60 fill: the fee buffer is 30 x 0.001 = EUR 0.03.
    await ledger.record_fill(rest_fill(order, amount="0.5"), NOW)
    await snapshot(ledger, order, ExchangeStatus.CANCELED, "0.5", fee=fee, currency=currency)
    async with live_database() as session:
        stored = await session.get_one(LiveOrderRecord, order.id)
        reservation = await session.get_one(LiveReservationRecord, order.id)
        state = await session.get_one(LiveStateRecord, 1)
        assert stored.totals_pending is not covered
        assert (IncidentType.ORDER_TOTALS in state.block_reasons) is not covered
        if covered:
            assert stored.status == "canceled"
            assert (reservation.status, reservation.reserved_quote) == ("active", D("0.03"))
        else:
            assert stored.status == "open"
            assert (reservation.status, reservation.reserved_quote) == ("held", D("30.06"))


@pytest.mark.asyncio
async def test_approval_expiry_is_checked_with_the_clock_under_the_ledger_lock(
    live_database: Sessions,
) -> None:
    clock = ManualClock()
    ledger = await armed(live_database, clock)
    approval, spec = terms()
    just_before = approval.expires_at - timedelta(seconds=1)

    def expire() -> None:
        clock.set(approval.expires_at)

    # Both calls start before expiry, but the lock is only released after it.
    with pytest.raises(LiveLedgerError):
        await after_lock_wait(
            live_database, ledger.reserve_entry(approval, spec, just_before), expire
        )
    clock.set(NOW)
    order = await ledger.reserve_entry(approval, spec, NOW)
    with pytest.raises(LiveLedgerError):
        await after_lock_wait(live_database, ledger.mark_submitting(order.id, just_before), expire)
    async with live_database() as session:
        assert (await session.get_one(LiveOrderRecord, order.id)).status == "prepared"


@pytest.mark.asyncio
async def test_fill_booking_time_is_taken_under_the_ledger_lock(
    live_database: Sessions,
) -> None:
    clock = ManualClock()
    ledger, entry, stop = await protected_position(live_database, clock)

    async def report_filled(at: datetime) -> None:
        await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR", at=at)

    await report_filled(NOW)
    during_wait = NOW + timedelta(seconds=1)
    booked_at = NOW + timedelta(seconds=2)

    def release() -> None:
        clock.set(booked_at)

    # The caller's time predates the wait for the competing transaction's lock.
    await after_lock_wait(live_database, ledger.record_fill(stop_fill("1"), NOW), release)

    # Observed while the booking waited for the lock, so it cannot certify the booked totals.
    await report_filled(during_wait)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert (await session.get_one(LiveOrderRecord, stop.id)).totals_pending
        assert position.status == "needs_review"
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
    await report_filled(booked_at)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert position.status == "closed"
        assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))


@pytest.mark.asyncio
async def test_fill_time_limit_is_taken_after_the_fill_is_written(
    live_database: Sessions,
) -> None:
    clock = ManualClock()
    ledger, entry, stop = await protected_position(live_database, clock)

    async def report_filled(at: datetime) -> None:
        await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR", at=at)

    await report_filled(NOW)
    locked_at = NOW + timedelta(seconds=1)
    between = NOW + timedelta(seconds=2)
    written_at = NOW + timedelta(seconds=3)
    # First reading when the lock is held, the next one after the fill is written.
    clock.readings = [locked_at, written_at]
    await ledger.record_fill(stop_fill("1"), NOW)
    assert not clock.readings

    # Observed after the lock was taken but before the fill was written.
    await report_filled(between)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert (await session.get_one(LiveOrderRecord, stop.id)).totals_pending
        assert position.status == "needs_review"
        assert (reservation.status, reservation.reserved_quote) == ("held", D("0.06"))
    await report_filled(written_at)
    async with live_database() as session:
        position = await session.get_one(LivePositionRecord, entry.id)
        reservation = await session.get_one(LiveReservationRecord, entry.id)
        assert position.status == "closed"
        assert (reservation.status, reservation.reserved_quote) == ("converted", D("0"))
