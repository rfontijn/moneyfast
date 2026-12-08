"""TASK-025E1: live proposals, portfolio figures, daily loss and manual release.

Runs on the isolated PostgreSQL schema of ``test_live_ledger`` and is skipped without
TEST_DATABASE_URL. The exchange is a fake writer; no live account or credentials are used.
"""

import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_live_execution import FakeWriter
from test_live_execution import verified as open_gate_fixture
from test_live_ledger import (
    LIVE_MIGRATIONS,
    NOW,
    D,
    Sessions,
    armed,
    fixed_clock,
    load_migration,
    rest_fill,
    snapshot,
    stop_fill,
    terms,
)
from test_live_ledger import live_database as isolated_live_database
from test_live_operator import KEY, OPERATOR_ID, harness, live_terms
from test_paper_trading_service import PROPOSAL_ID, T0, make_limits

from app.domain.market import TimeFrame
from app.infrastructure.persistence.live_records import (
    LiveIncidentRecord,
    LiveOrderRecord,
    LiveReservationRecord,
)
from app.live_trading.execution import LiveExecutionConfig, LiveExecutionService
from app.live_trading.gateway import LiveProposalStateError
from app.live_trading.models import (
    EntryOrderSpec,
    ExchangeStatus,
    IncidentType,
    LiveApproval,
    LiveOrder,
    OrderRole,
    OrderStatus,
    TradingStatus,
)
from app.live_trading.proposals import LiveProposal, LiveProposalStatus, ProposalTerms
from app.live_trading.service import (
    LiveLedgerError,
    LiveProposalConflictError,
    LiveTradingLedger,
)
from app.paper_trading.inputs import SignalKey
from app.risk import RiskEngine
from app.risk.models import RiskAssessment, RiskAssessmentStatus

live_database = isolated_live_database
verified = open_gate_fixture
REASON = "Checked Bitvavo order history and balance"
ASSESSMENT = RiskAssessment(
    status=RiskAssessmentStatus.ELIGIBLE,
    reasons=(),
    quantity=D("1"),
    estimated_entry_fill=D("60"),
    estimated_stop_fill=D("50"),
    estimated_target_fill=D("70"),
    estimated_risk=D("10"),
    estimated_reward=D("10"),
    reward_risk_ratio=D("1"),
    explanation="Synthetic eligible assessment.",
)


def signal_key() -> SignalKey:
    return SignalKey(
        instrument_id=uuid4(),
        source="bitvavo",
        timeframe=TimeFrame.M1,
        candle_open_time=NOW,
        strategy_id="ema_trend_rsi",
        strategy_version="1.0.0",
    )


def proposal_for(approval: LiveApproval, spec: EntryOrderSpec, **changes: Any) -> LiveProposal:
    """A pending proposal offering exactly this approval and entry."""
    values: dict[str, Any] = {
        "id": uuid4(),
        "proposal_hash": approval.proposal_hash,
        "signal_key": signal_key(),
        "terms": ProposalTerms(
            market=approval.market,
            amount=approval.amount,
            limit_price=spec.limit_price,
            max_total_cost=approval.max_total_cost,
            stop_trigger=approval.stop_trigger,
            trigger_reference=approval.trigger_reference,
            take_profit=approval.take_profit,
            max_taker_fee_rate=spec.max_taker_fee_rate,
        ),
        "risk_binding_hash": approval.risk_binding_hash,
        "risk_evaluated_at": approval.risk_evaluated_at,
        "assessment": ASSESSMENT,
        "status": LiveProposalStatus.PENDING,
        "created_at": NOW,
        "expires_at": NOW + timedelta(minutes=2),
        "updated_at": NOW,
    }
    return LiveProposal(**(values | changes))


async def order_count(sessions: Sessions) -> int:
    async with sessions() as session:
        return len(list(await session.scalars(select(LiveOrderRecord.id))))


async def reservation_status(sessions: Sessions, entry_id: UUID) -> tuple[str, Any]:
    async with sessions() as session:
        row = await session.get_one(LiveReservationRecord, entry_id)
        return row.status, row.reserved_quote


async def open_kinds(ledger: LiveTradingLedger) -> set[IncidentType]:
    return {incident.kind for incident in await ledger.incidents(open_only=True)}


# Proposals.


@pytest.mark.asyncio
async def test_one_proposal_per_id_and_per_signal(live_database: Sessions) -> None:
    ledger = LiveTradingLedger(live_database, fixed_clock)
    proposal = proposal_for(*terms())
    assert await ledger.create_proposal(proposal) == (proposal, True)
    assert await ledger.proposal(proposal.id) == proposal
    assert await ledger.create_proposal(proposal) == (proposal, False)
    with pytest.raises(LiveProposalConflictError):
        await ledger.create_proposal(
            proposal_for(*terms(), id=proposal.id, signal_key=signal_key())
        )
    with pytest.raises(LiveProposalConflictError):
        await ledger.create_proposal(proposal_for(*terms(), signal_key=proposal.signal_key))
    assert await ledger.proposal(uuid4()) is None


@pytest.mark.asyncio
async def test_reserving_from_a_proposal_approves_it_in_the_same_transaction(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    proposal = proposal_for(approval, spec)
    await ledger.create_proposal(proposal)
    order = await ledger.reserve_entry(approval, spec, NOW, proposal_id=proposal.id)
    stored = await ledger.proposal(proposal.id)
    assert stored is not None
    assert (stored.status, stored.entry_id) == (LiveProposalStatus.APPROVED, order.id)
    again, again_spec = terms()
    with pytest.raises(LiveLedgerError):
        await ledger.reserve_entry(
            again.model_copy(update={"proposal_hash": approval.proposal_hash}),
            again_spec,
            NOW,
            proposal_id=proposal.id,
        )
    with pytest.raises(LiveLedgerError):
        await ledger.cancel_proposal(proposal.id, NOW)
    assert await order_count(live_database) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["amount", "risk", "hash", "expired", "cancelled", "unknown"])
async def test_an_approval_that_differs_from_its_proposal_reserves_nothing(
    live_database: Sessions, case: str
) -> None:
    clock_now = NOW + timedelta(minutes=1) if case == "expired" else NOW
    ledger = await armed(live_database, lambda: clock_now)
    approval, spec = terms()
    proposal = proposal_for(approval, spec, expires_at=NOW + timedelta(minutes=1))
    await ledger.create_proposal(proposal)
    proposal_id = proposal.id
    if case == "amount":
        approval = approval.model_copy(update={"amount": D("0.5"), "max_protect_base": D("0.5")})
        spec = spec.model_copy(update={"amount": D("0.5")})
    elif case == "risk":
        approval = approval.model_copy(update={"risk_binding_hash": "f" * 64})
    elif case == "hash":
        approval = approval.model_copy(update={"proposal_hash": "e" * 64})
    elif case == "cancelled":
        assert (await ledger.cancel_proposal(proposal_id, NOW)).status is (
            LiveProposalStatus.CANCELLED
        )
    elif case == "unknown":
        proposal_id = uuid4()
    with pytest.raises(LiveLedgerError):
        await ledger.reserve_entry(approval, spec, NOW, proposal_id=proposal_id)
    assert await order_count(live_database) == 0
    stored = await ledger.proposal(proposal.id)
    assert stored is not None and stored.entry_id is None


@pytest.mark.asyncio
async def test_approval_through_the_gateway_reserves_and_sends_exactly_once(
    live_database: Sessions, verified: None
) -> None:
    ledger = await armed(live_database, lambda: T0)
    writer = FakeWriter([])
    market_terms = harness().terms
    market_terms.market_terms.return_value = live_terms()
    execution = LiveExecutionService(
        ledger,
        writer,
        market_terms,
        RiskEngine(make_limits()),
        lambda: T0,
        config=LiveExecutionConfig(enabled=True, operator_id=OPERATOR_ID),
    )
    h = harness(ledger=ledger, execution=execution)
    created = await h.gateway.create(PROPOSAL_ID, KEY)
    assert created.created and created.proposal is not None
    result = await h.gateway.approve(PROPOSAL_ID)
    assert result.submission.outcome == "submitted"
    assert result.proposal.status is LiveProposalStatus.APPROVED
    assert result.proposal.entry_id == result.submission.order_id
    [placement] = writer.entries
    assert (placement.market, placement.amount, placement.limit_price) == (
        "BTC-EUR",
        D("0.091"),
        D("99"),
    )
    assert placement.operator_id == OPERATOR_ID
    with pytest.raises(LiveProposalStateError, match="proposal_not_pending"):
        await h.gateway.approve(PROPOSAL_ID)
    assert len(writer.entries) == 1


# Portfolio and daily loss.


async def filled_entry(
    sessions: Sessions, clock: Callable[[], datetime] = fixed_clock
) -> tuple[LiveTradingLedger, LiveOrder, LiveApproval]:
    """An armed ledger with one settled, filled entry of 1 BTC at 60 EUR without fees."""
    ledger = await armed(sessions, clock)
    approval, spec = terms()
    entry = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(entry.id, NOW)
    await snapshot(ledger, entry, ExchangeStatus.NEW)
    fill = rest_fill(entry).model_copy(
        update={"settled": True, "fee": D("0"), "fee_currency": "EUR"}
    )
    await ledger.record_fill(fill, NOW)
    await snapshot(ledger, entry, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    return ledger, entry, approval


async def submitted_stop(
    ledger: LiveTradingLedger, entry: LiveOrder, approval: LiveApproval
) -> LiveOrder:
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
    await ledger.mark_submitting(stop.id, NOW)
    return stop


@pytest.mark.asyncio
async def test_portfolio_counts_open_cost_per_market(live_database: Sessions) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    stop = await submitted_stop(ledger, entry, approval)
    await snapshot(ledger, stop, ExchangeStatus.AWAITING_TRIGGER)
    btc = await ledger.portfolio("BTC-EUR", NOW)
    assert (btc.cap_quote, btc.available_quote, btc.open_positions) == (D("100"), D("40"), 1)
    assert (btc.instrument_exposure, btc.daily_loss) == (D("60"), D("0"))
    assert (await ledger.portfolio("ETH-EUR", NOW)).instrument_exposure == D("0")


@pytest.mark.asyncio
async def test_daily_loss_is_cost_minus_stop_proceeds_after_eur_fees(
    live_database: Sessions,
) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    stop = await submitted_stop(ledger, entry, approval)
    await snapshot(ledger, stop, ExchangeStatus.AWAITING_TRIGGER)
    sold = stop_fill("1").model_copy(update={"price": D("50"), "fee": D("0.5")})
    await ledger.record_fill(sold, NOW)
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0.5", currency="EUR")
    assert await ledger.daily_loss(NOW) == D("10.5")
    assert await ledger.daily_loss(NOW + timedelta(hours=23, minutes=59)) == D("10.5")
    assert await ledger.daily_loss(NOW + timedelta(days=1)) == D("0")
    figures = await ledger.portfolio("BTC-EUR", NOW)
    assert (figures.available_quote, figures.open_positions, figures.daily_loss) == (
        D("100"),
        0,
        D("10.5"),
    )


@pytest.mark.asyncio
async def test_a_profitable_close_never_offsets_the_daily_loss(live_database: Sessions) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    stop = await submitted_stop(ledger, entry, approval)
    await snapshot(ledger, stop, ExchangeStatus.AWAITING_TRIGGER)
    await ledger.record_fill(stop_fill("1"), NOW)
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    assert await ledger.daily_loss(NOW) == D("0")


# Operator overviews (TASK-025F1).


@pytest.mark.asyncio
async def test_pending_proposal_overview_is_newest_first(live_database: Sessions) -> None:
    ledger = LiveTradingLedger(live_database, fixed_clock)
    earlier, earliest = NOW - timedelta(minutes=1), NOW - timedelta(minutes=2)
    older = proposal_for(*terms(), created_at=earlier, risk_evaluated_at=earlier)
    newer = proposal_for(*terms())
    cancelled = proposal_for(*terms(), created_at=earliest, risk_evaluated_at=earliest)
    for proposal in (older, newer, cancelled):
        await ledger.create_proposal(proposal)
    await ledger.cancel_proposal(cancelled.id, NOW)
    pending = await ledger.proposals(pending_only=True, limit=10)
    assert [item.id for item in pending] == [newer.id, older.id]
    everything = await ledger.proposals(pending_only=False, limit=10)
    assert [item.id for item in everything] == [newer.id, older.id, cancelled.id]
    assert [item.id for item in await ledger.proposals(pending_only=False, limit=1)] == [newer.id]


@pytest.mark.asyncio
async def test_position_overview_follows_the_single_stop_until_close(
    live_database: Sessions,
) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    [unprotected] = await ledger.positions(open_only=True, limit=10)
    assert unprotected.entry.id == entry.id and unprotected.stop is None
    assert unprotected.approval is not None
    assert unprotected.approval.proposal_hash == approval.proposal_hash
    assert unprotected.approval.protection_deadline == approval.protection_deadline
    assert (unprotected.position.net_base, unprotected.position.cost_quote) == (D("1"), D("60"))

    stop = await submitted_stop(ledger, entry, approval)
    await snapshot(ledger, stop, ExchangeStatus.AWAITING_TRIGGER)
    [protected] = await ledger.positions(open_only=True, limit=10)
    assert protected.stop is not None and protected.stop.id == stop.id
    assert protected.stop.status is OrderStatus.OPEN

    await ledger.record_fill(stop_fill("1"), NOW)
    await snapshot(ledger, stop, ExchangeStatus.FILLED, "1", fee="0", currency="EUR")
    assert await ledger.positions(open_only=True, limit=10) == []
    [closed] = await ledger.positions(open_only=False, limit=10)
    assert closed.entry.id == entry.id and closed.stop is not None


# Manual release of an unknown order (B-08).


@pytest.mark.asyncio
async def test_operator_releases_an_unknown_entry_and_the_incident_stays_recorded(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    entry = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(entry.id, NOW)
    await ledger.mark_unknown(entry.id, NOW)
    assert (await reservation_status(live_database, entry.id))[0] == "held"
    with pytest.raises(ValidationError):
        await ledger.release_unknown(entry.id, "   ", NOW)

    await ledger.release_unknown(entry.id, REASON, NOW)
    async with live_database() as session:
        assert (await session.get_one(LiveOrderRecord, entry.id)).status == "released"
        [incident] = list(await session.scalars(select(LiveIncidentRecord)))
    assert (incident.kind, incident.resolution_reason) == ("unknown_submit", REASON)
    assert incident.resolved_at is not None
    assert await reservation_status(live_database, entry.id) == ("released", D("0"))
    state = await ledger.state()
    assert (state.status, state.block_reasons) == (TradingStatus.BLOCKED, ())
    with pytest.raises(LiveLedgerError):
        await ledger.release_unknown(entry.id, REASON, NOW)
    assert (await ledger.set_state(TradingStatus.ARMED)).status is TradingStatus.ARMED

    # Later evidence that the order did reach the exchange is a conflict, never a booking.
    await snapshot(ledger, entry, ExchangeStatus.NEW, at=NOW + timedelta(seconds=1))
    assert IncidentType.ORDER_CONFLICT in await open_kinds(ledger)
    assert (await ledger.state()).status is TradingStatus.BLOCKED


@pytest.mark.asyncio
async def test_only_an_unknown_order_without_exchange_identity_is_released(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    prepared = await ledger.reserve_entry(*terms(), NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.release_unknown(prepared.id, REASON, NOW)
    await ledger.mark_submitting(prepared.id, NOW)
    await ledger.mark_unknown(prepared.id, NOW)
    # The exchange reports the order after all: it is no longer unknown.
    await snapshot(ledger, prepared, ExchangeStatus.NEW)
    with pytest.raises(LiveLedgerError):
        await ledger.release_unknown(prepared.id, REASON, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.release_unknown(uuid4(), REASON, NOW)


@pytest.mark.asyncio
async def test_a_released_stop_leaves_the_position_unprotected_without_a_second_stop(
    live_database: Sessions,
) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    stop = await submitted_stop(ledger, entry, approval)
    await ledger.mark_unknown(stop.id, NOW)
    await ledger.release_unknown(stop.id, REASON, NOW)
    assert IncidentType.PROTECTION in await open_kinds(ledger)
    assert IncidentType.UNKNOWN_SUBMIT not in await open_kinds(ledger)
    state = await ledger.state()
    assert state.status is TradingStatus.BLOCKED
    assert IncidentType.PROTECTION in state.block_reasons
    second = stop.model_copy(update={"id": uuid4(), "client_order_id": uuid4()})
    with pytest.raises(LiveLedgerError):
        await ledger.register_protective_stop(second, NOW)


@pytest.mark.asyncio
async def test_downgrade_refuses_released_orders() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_live_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    migrations = [load_migration(name) for name in LIVE_MIGRATIONS]

    def run(connection: Connection, operation: Callable[[], None]) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        def upgrade_all(sync: Connection) -> None:
            for migration in migrations:
                run(sync, migration.upgrade)

        async with engine.begin() as connection:
            await connection.run_sync(upgrade_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        ledger = await armed(sessions)
        entry = await ledger.reserve_entry(*terms(), NOW)
        await ledger.mark_submitting(entry.id, NOW)
        await ledger.mark_unknown(entry.id, NOW)
        await ledger.release_unknown(entry.id, REASON, NOW)
        with pytest.raises(RuntimeError, match="released"):
            async with engine.begin() as connection:
                await connection.run_sync(lambda sync: run(sync, migrations[-1].downgrade))
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()
