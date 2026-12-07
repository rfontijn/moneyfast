"""Read-only history scan: Get orders and Get trade history through the LiveTradingLedger.

Fake readers only: no network and never a live account. Ledger tests use the isolated
PostgreSQL schema from ``test_live_ledger`` and are skipped without ``TEST_DATABASE_URL``.
"""

from datetime import datetime, timedelta
from typing import Any, NoReturn
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from test_live_ledger import NOW, D, Sessions, armed, terms
from test_live_ledger import live_database as isolated_live_database
from test_order_reconciliation import incident_kinds, link, local_order, order_fill, view

from app.infrastructure.persistence.live_records import (
    LiveFillRecord,
    LiveOrderRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading.exchange import (
    ExchangeOrderPage,
    ExchangeOrderView,
    ExchangeTrade,
    ExchangeTradePage,
    ReadOutcome,
)
from app.live_trading.history_reconciliation import (
    MILLISECOND,
    Coverage,
    HistoryScanner,
    HistoryScanReport,
    ScanOutcome,
    UnknownOwnOrder,
    WindowScan,
    trade_windows,
)
from app.live_trading.models import (
    ExchangeStatus,
    FillSource,
    IncidentType,
    LiveFill,
    LiveOrder,
    OrderStatus,
    ReconciliationIncident,
)
from app.live_trading.reconciliation import (
    OrderReconciler,
    OrderReconciliation,
    ReconciliationOutcome,
    ReconciliationReport,
)
from app.live_trading.service import LiveLedgerError, LiveTradingLedger

live_database = isolated_live_database
OPERATOR = 42
START = NOW - timedelta(hours=1)
ALLOWED = {"order_by_exchange_id", "order_by_client_id", "record_fill", "open_incident_once"}
OrderItem = ExchangeOrderPage | Exception
TradeItem = ExchangeTradePage | Exception


class FakeReader:
    """Returns scripted pages in call order; an exhausted script reads an empty page."""

    def __init__(
        self, *, orders: tuple[OrderItem, ...] = (), trades: tuple[TradeItem, ...] = ()
    ) -> None:
        self.orders = list(orders)
        self.trades = list(trades)
        self.calls: list[tuple[str, str, datetime | None, datetime | None]] = []

    async def get_orders(
        self,
        market: str,
        *,
        limit: int,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> ExchangeOrderPage:
        self.calls.append(("orders", market, start, end))
        item = self.orders.pop(0) if self.orders else ExchangeOrderPage(outcome=ReadOutcome.FOUND)
        if isinstance(item, Exception):
            raise item
        return item

    async def get_trade_history(
        self, market: str, *, limit: int, start: datetime, end: datetime
    ) -> ExchangeTradePage:
        self.calls.append(("trades", market, start, end))
        item = self.trades.pop(0) if self.trades else ExchangeTradePage(outcome=ReadOutcome.FOUND)
        if isinstance(item, Exception):
            raise item
        return item


class FakeLedger:
    """In-memory ledger offering only the permitted operations; records each call."""

    def __init__(self, *orders: LiveOrder, reject_fills: bool = False) -> None:
        self.orders = list(orders)
        self.reject_fills = reject_fills
        self.calls: list[str] = []
        self.fills: list[LiveFill] = []
        self.incidents: list[ReconciliationIncident] = []

    async def order_by_exchange_id(self, market: str, exchange_order_id: str) -> LiveOrder | None:
        self.calls.append("order_by_exchange_id")
        return next(
            (
                order
                for order in self.orders
                if (order.market, order.exchange_order_id) == (market, exchange_order_id)
            ),
            None,
        )

    async def order_by_client_id(self, client_order_id: UUID) -> LiveOrder | None:
        self.calls.append("order_by_client_id")
        return next(
            (order for order in self.orders if order.client_order_id == client_order_id), None
        )

    async def record_fill(self, fill: LiveFill, now: datetime) -> None:
        self.calls.append("record_fill")
        if self.reject_fills:
            raise LiveLedgerError("fill does not belong to a known ScalpAI order")
        self.fills.append(fill)

    async def open_incident_once(self, incident: ReconciliationIncident) -> bool:
        self.calls.append("open_incident_once")
        if any(
            (item.order_id, item.description) == (incident.order_id, incident.description)
            for item in self.incidents
        ):
            return False
        self.incidents.append(incident)
        return True

    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"the scanner used a forbidden ledger operation: {name}")


class FixedConfirmer(OrderReconciler):
    """A Get order reconciler stand-in that only counts its cycles."""

    def __init__(self, *outcomes: ReconciliationOutcome, order_id: UUID | None = None) -> None:
        self.cycles = 0
        self.outcomes = outcomes
        self.order_id = order_id

    async def run_cycle(self) -> ReconciliationReport:
        self.cycles += 1
        return ReconciliationReport(
            results=tuple(
                OrderReconciliation(order_id=self.order_id or uuid4(), outcome=outcome)
                for outcome in self.outcomes
            )
        )


def trade(
    fill_id: str,
    at: datetime = NOW,
    *,
    order_id: str = "order-1",
    client: UUID | None = None,
    operator: int = OPERATOR,
    amount: str = "0.5",
    market: str = "BTC-EUR",
) -> ExchangeTrade:
    fill = LiveFill(
        market=market,
        exchange_order_id=order_id,
        fill_id=fill_id,
        amount=D(amount),
        price=D("60"),
        taker=True,
        settled=True,
        fee=D("0.03"),
        fee_currency="EUR",
        source=FillSource.REST_TRADES,
        executed_at=at,
    )
    return ExchangeTrade(fill=fill, client_order_id=client, operator_id=operator)


def trades(*items: ExchangeTrade) -> ExchangeTradePage:
    return ExchangeTradePage(outcome=ReadOutcome.FOUND, trades=items)


def orders(*items: ExchangeOrderView, external: tuple[str, ...] = ()) -> ExchangeOrderPage:
    return ExchangeOrderPage(outcome=ReadOutcome.FOUND, orders=items, external_order_ids=external)


def failed_trades(outcome: ReadOutcome) -> ExchangeTradePage:
    return ExchangeTradePage(outcome=outcome)


def scanner(
    ledger: Any,
    reader: FakeReader,
    *,
    confirmer: OrderReconciler | None = None,
    page_limit: int = 1000,
    max_pages: int = 50,
) -> HistoryScanner:
    return HistoryScanner(
        ledger,
        reader,
        lambda: NOW,
        operator_id=OPERATOR,
        confirmer=confirmer,
        page_limit=page_limit,
        max_pages=max_pages,
    )


async def scan(
    ledger: Any, reader: FakeReader, markets: tuple[str, ...] = ("BTC-EUR",), **options: Any
) -> HistoryScanReport:
    return await scanner(ledger, reader, **options).scan(markets, start=START, end=NOW)


def trade_window(report: HistoryScanReport, index: int = 0) -> WindowScan:
    return [window for window in report.windows if window.source == "trades"][index]


# Windows and pagination.


def test_trade_windows_overlap_by_one_millisecond_newest_first() -> None:
    end = NOW
    start = end - timedelta(hours=50)
    windows = trade_windows(start, end)

    assert windows[0] == (end - timedelta(hours=24), end)
    assert windows[1][1] == windows[0][0] + MILLISECOND
    assert windows[-1][0] == start
    assert len(windows) == 3
    assert all(high - low <= timedelta(hours=24) for low, high in windows)
    assert trade_windows(end - timedelta(hours=24), end) == [(end - timedelta(hours=24), end)]
    assert trade_windows(end, end) == [(end, end)]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (NOW, NOW - MILLISECOND),
        (NOW - timedelta(microseconds=1500), NOW),
        (NOW.replace(tzinfo=None), NOW),
        (NOW - timedelta(days=40), NOW),
    ],
)
def test_trade_windows_reject_invalid_or_unbounded_ranges(start: datetime, end: datetime) -> None:
    with pytest.raises(ValueError):
        trade_windows(start, end)


@pytest.mark.asyncio
async def test_backward_pagination_dedupes_the_inclusive_boundary() -> None:
    # A reconciled terminal order: its trades need no Get order recheck.
    local = local_order(status=OrderStatus.FILLED)
    newest, middle, oldest = (NOW - timedelta(minutes=minutes) for minutes in (1, 2, 3))
    reader = FakeReader(
        trades=(
            trades(trade("fill-3", newest), trade("fill-2", middle)),
            trades(trade("fill-2", middle), trade("fill-1", oldest)),
            trades(trade("fill-1", oldest)),
        )
    )
    ledger = FakeLedger(local)

    report = await scan(ledger, reader, page_limit=2)

    assert [call[3] for call in reader.calls if call[0] == "trades"] == [
        NOW,
        middle + MILLISECOND,
        oldest + MILLISECOND,
    ]
    assert ledger.fills == []
    window = trade_window(report)
    assert (window.pages, window.fetched, window.rechecked, window.deduplicated) == (3, 5, 3, 2)
    assert window.processed == 0
    assert window.coverage == Coverage.EXHAUSTED_UNCONFIRMED
    assert report.outcome == ScanOutcome.COMPLETED_UNCONFIRMED


@pytest.mark.asyncio
async def test_full_page_with_a_single_timestamp_is_incomplete_without_id_cursor() -> None:
    reader = FakeReader(trades=(trades(trade("fill-2"), trade("fill-1")),))

    report = await scan(FakeLedger(local_order()), reader, page_limit=2)

    assert len([call for call in reader.calls if call[0] == "trades"]) == 1
    assert trade_window(report).coverage == Coverage.INCOMPLETE
    assert report.outcome == ScanOutcome.INCOMPLETE


@pytest.mark.asyncio
async def test_page_budget_ends_a_window_as_incomplete() -> None:
    pages = tuple(
        trades(
            trade(f"fill-{index}a", NOW - timedelta(minutes=2 * index)),
            trade(f"fill-{index}b", NOW - timedelta(minutes=2 * index + 1)),
        )
        for index in range(5)
    )
    reader = FakeReader(trades=pages)

    report = await scan(FakeLedger(local_order()), reader, page_limit=2, max_pages=2)

    assert (trade_window(report).pages, trade_window(report).coverage) == (2, Coverage.INCOMPLETE)
    assert report.outcome == ScanOutcome.INCOMPLETE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        trades(trade("fill-1", NOW - timedelta(minutes=2)), trade("fill-2", NOW)),
        trades(trade("fill-1", START - MILLISECOND)),
        trades(trade("fill-1", NOW + MILLISECOND)),
    ],
)
async def test_unsorted_or_out_of_window_page_fails_without_booking(
    page: ExchangeTradePage,
) -> None:
    ledger = FakeLedger(local_order())

    report = await scan(ledger, FakeReader(trades=(page,)))

    assert trade_window(report).coverage == Coverage.FAILED
    assert trade_window(report).failure == ReadOutcome.INVALID_PAYLOAD
    assert ledger.fills == []
    assert report.outcome == ScanOutcome.INVALID_PAYLOAD


@pytest.mark.asyncio
async def test_rate_limit_stops_the_scan_and_skips_the_remaining_ranges() -> None:
    reader = FakeReader(trades=(failed_trades(ReadOutcome.RATE_LIMITED),))
    confirmer = FixedConfirmer()

    report = await scan(FakeLedger(), reader, ("BTC-EUR", "ETH-EUR"), confirmer=confirmer)

    assert [call[:2] for call in reader.calls] == [("orders", "BTC-EUR"), ("trades", "BTC-EUR")]
    assert [window.coverage for window in report.windows] == [
        Coverage.EXHAUSTED_UNCONFIRMED,
        Coverage.FAILED,
        Coverage.SKIPPED,
        Coverage.SKIPPED,
    ]
    assert confirmer.cycles == 0
    assert report.outcome == ScanOutcome.RATE_LIMITED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "outcome"),
    [
        (failed_trades(ReadOutcome.UNAVAILABLE), ScanOutcome.UNAVAILABLE),
        (ValueError("rejected argument"), ScanOutcome.UNAVAILABLE),
    ],
)
async def test_unavailable_trade_read_is_reported_without_mutation(
    page: TradeItem, outcome: ScanOutcome
) -> None:
    ledger = FakeLedger(local_order())

    report = await scan(ledger, FakeReader(trades=(page,)))

    assert ledger.calls == []
    assert trade_window(report).coverage == Coverage.FAILED
    assert report.outcome == outcome


# Ownership and booking.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (OrderStatus.OPEN, ScanOutcome.INCOMPLETE),
        (OrderStatus.FILLED, ScanOutcome.COMPLETED_UNCONFIRMED),
    ],
)
async def test_trade_of_a_known_order_is_never_booked_but_rechecked(
    status: OrderStatus, outcome: ScanOutcome
) -> None:
    # TASK-025D0, B-09: trade-history fill IDs are not proven equal to Get order fill IDs.
    local = local_order(status=status)
    ledger = FakeLedger(local)

    report = await scan(
        ledger, FakeReader(trades=(trades(trade("fill-1", client=local.client_order_id)),))
    )

    assert ledger.fills == []
    assert "record_fill" not in ledger.calls
    assert set(ledger.calls) <= ALLOWED
    window = trade_window(report)
    assert (window.processed, window.rechecked) == (0, 1)
    # An unreconciled order is left to the Get order reconciler in this scan.
    assert report.unresolved_orders == ((local.id,) if status == OrderStatus.OPEN else ())
    assert report.outcome == outcome


@pytest.mark.asyncio
async def test_rechecked_order_confirmed_by_get_order_completes_the_scan() -> None:
    local = local_order()
    confirmer = FixedConfirmer(ReconciliationOutcome.RECONCILED, order_id=local.id)

    report = await scan(
        FakeLedger(local),
        FakeReader(trades=(trades(trade("fill-1", client=local.client_order_id)),)),
        confirmer=confirmer,
    )

    assert confirmer.cycles == 1
    assert report.outcome == ScanOutcome.COMPLETED_UNCONFIRMED


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [OrderStatus.SUBMITTING, OrderStatus.UNKNOWN])
async def test_client_id_match_without_exchange_identity_is_left_to_get_order(
    status: OrderStatus,
) -> None:
    local = local_order(linked=False, status=status)
    ledger = FakeLedger(local)

    report = await scan(
        ledger, FakeReader(trades=(trades(trade("fill-1", client=local.client_order_id)),))
    )

    assert ledger.fills == []
    assert ledger.incidents == []
    assert report.unresolved_orders == (local.id,)
    # Until Get order links the identity, the scan cannot claim even unconfirmed coverage.
    assert report.outcome == ScanOutcome.INCOMPLETE


@pytest.mark.asyncio
async def test_unresolved_order_linked_by_get_order_in_the_same_scan_is_not_incomplete() -> None:
    local = local_order(linked=False, status=OrderStatus.UNKNOWN)
    confirmer = FixedConfirmer(ReconciliationOutcome.RECONCILED, order_id=local.id)

    report = await scan(
        FakeLedger(local),
        FakeReader(trades=(trades(trade("fill-1", client=local.client_order_id)),)),
        confirmer=confirmer,
    )

    assert report.unresolved_orders == (local.id,)
    assert report.outcome == ScanOutcome.COMPLETED_UNCONFIRMED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        OrderStatus.PREPARED,
        OrderStatus.EXPIRED,
        OrderStatus.OPEN,
        OrderStatus.CANCELED,
    ],
)
@pytest.mark.parametrize("source", ["orders", "trades"])
async def test_exchange_evidence_for_an_unlinkable_local_order_blocks(
    status: OrderStatus, source: str
) -> None:
    local = local_order(linked=False, status=status)
    ledger = FakeLedger(local)
    if source == "orders":
        page = orders(view(local, ExchangeStatus.FILLED, order_fill(), exchange_id="order-1"))
        reader = FakeReader(orders=(page,))
    else:
        reader = FakeReader(trades=(trades(trade("fill-1", client=local.client_order_id)),))

    report = await scan(ledger, reader)

    assert ledger.fills == []
    assert [(item.kind, item.order_id) for item in ledger.incidents] == [
        (IncidentType.ORDER_CONFLICT, local.id),
    ]
    assert report.unresolved_orders == ()
    assert report.conflicts == (local.id,)
    assert report.outcome == ScanOutcome.LEDGER_CONFLICT


@pytest.mark.asyncio
async def test_unknown_own_order_opens_one_incident_and_books_nothing() -> None:
    ledger = FakeLedger()
    page = trades(
        trade("fill-2", order_id="ghost-1"), trade("fill-1", NOW - MILLISECOND, order_id="ghost-1")
    )

    report = await scan(ledger, FakeReader(trades=(page,)))

    assert ledger.fills == []
    assert len(ledger.incidents) == 1
    assert ledger.incidents[0].kind == IncidentType.ORDER_CONFLICT
    assert "ghost-1" in ledger.incidents[0].description
    assert report.unknown_own_orders == (
        UnknownOwnOrder(market="BTC-EUR", exchange_order_id="ghost-1"),
    )
    assert trade_window(report).rejected == 2
    assert report.outcome == ScanOutcome.UNKNOWN_OWN_ORDER


@pytest.mark.asyncio
async def test_trades_of_other_operators_are_external_and_never_imported() -> None:
    ledger = FakeLedger()

    report = await scan(
        ledger, FakeReader(trades=(trades(trade("fill-1", order_id="other-1", operator=7)),))
    )

    assert ledger.fills == []
    assert ledger.incidents == []
    assert trade_window(report).external == 1
    assert report.outcome == ScanOutcome.COMPLETED_UNCONFIRMED


@pytest.mark.asyncio
async def test_conflicting_client_identity_blocks_without_booking() -> None:
    linked = local_order()
    other = local_order(linked=False)
    elsewhere = local_order().model_copy(update={"exchange_order_id": "order-9"})
    ledger = FakeLedger(linked, other, elsewhere)
    page = trades(
        trade("fill-2", client=other.client_order_id),
        trade("fill-1", NOW - MILLISECOND, order_id="order-5", client=elsewhere.client_order_id),
    )

    report = await scan(ledger, FakeReader(trades=(page,)))

    assert ledger.fills == []
    assert {incident.order_id for incident in ledger.incidents} == {linked.id, elsewhere.id}
    assert set(report.conflicts) == {linked.id, elsewhere.id}
    assert report.outcome == ScanOutcome.LEDGER_CONFLICT


@pytest.mark.asyncio
async def test_ledger_rejection_is_reported_and_the_scan_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    local = local_order()
    ledger = FakeLedger(local, reject_fills=True)
    page = orders(
        view(local, ExchangeStatus.FILLED, order_fill("fill-1", "0.5"), order_fill("fill-2", "0.5"))
    )

    report = await scan(ledger, FakeReader(orders=(page,)))

    assert ledger.calls.count("record_fill") == 2
    assert report.windows[0].rejected == 2
    assert report.outcome == ScanOutcome.LEDGER_CONFLICT
    assert "history fill rejected" in caplog.text


@pytest.mark.asyncio
async def test_order_list_books_fills_of_known_orders_and_counts_external_ones() -> None:
    local = local_order()
    stranger = local_order().model_copy(update={"exchange_order_id": "order-7"})
    page = orders(
        view(local, ExchangeStatus.FILLED, order_fill(fee="0.06")),
        view(stranger, ExchangeStatus.NEW, exchange_id="order-7"),
        external=("external-1",),
    )
    ledger = FakeLedger(local)

    report = await scan(ledger, FakeReader(orders=(page,)))

    assert [(fill.fill_id, fill.source) for fill in ledger.fills] == [
        ("fill-1", FillSource.REST_ORDER),
    ]
    window = report.windows[0]
    assert (window.source, window.processed, window.external) == ("orders", 1, 2)
    assert window.coverage == Coverage.EXHAUSTED_UNCONFIRMED


@pytest.mark.asyncio
async def test_full_order_list_page_is_incomplete() -> None:
    local = local_order()
    page = orders(view(local, ExchangeStatus.NEW), external=("external-1",))

    report = await scan(FakeLedger(local), FakeReader(orders=(page,)), page_limit=2)

    assert report.windows[0].coverage == Coverage.INCOMPLETE
    assert report.outcome == ScanOutcome.INCOMPLETE


@pytest.mark.asyncio
async def test_order_list_contradicting_a_closed_order_is_a_conflict() -> None:
    local = local_order(status=OrderStatus.CANCELED)
    page = orders(view(local, ExchangeStatus.FILLED, order_fill(fee="0.06")))
    ledger = FakeLedger(local)

    report = await scan(ledger, FakeReader(orders=(page,)))

    assert ledger.fills == []
    assert [incident.order_id for incident in ledger.incidents] == [local.id]
    assert report.outcome == ScanOutcome.LEDGER_CONFLICT


# Confirmation and configuration.


@pytest.mark.asyncio
async def test_get_order_confirmation_runs_after_booking() -> None:
    confirmer = FixedConfirmer(ReconciliationOutcome.RECONCILED)

    report = await scan(FakeLedger(), FakeReader(), confirmer=confirmer)

    assert confirmer.cycles == 1
    assert report.confirmation is not None
    assert report.outcome == ScanOutcome.COMPLETED_UNCONFIRMED


@pytest.mark.asyncio
async def test_unconfirmed_totals_leave_the_scan_incomplete() -> None:
    confirmer = FixedConfirmer(ReconciliationOutcome.UNSTABLE)

    report = await scan(FakeLedger(), FakeReader(), confirmer=confirmer)

    assert report.outcome == ScanOutcome.INCOMPLETE


@pytest.mark.parametrize(
    "options",
    [
        {"operator_id": True},
        {"operator_id": "42"},
        {"operator_id": 2**63},
        {"page_limit": 0},
        {"page_limit": 1001},
        {"max_pages": 0},
    ],
)
def test_invalid_scanner_configuration_is_rejected(options: dict[str, Any]) -> None:
    values: dict[str, Any] = {"operator_id": OPERATOR}
    values.update(options)
    with pytest.raises(ValueError):
        HistoryScanner(FakeLedger(), FakeReader(), lambda: NOW, **values)


def test_scanner_repr_does_not_show_the_operator_id() -> None:
    assert str(OPERATOR) not in repr(scanner(FakeLedger(), FakeReader()))


@pytest.mark.asyncio
async def test_duplicate_markets_are_rejected() -> None:
    history = scanner(FakeLedger(), FakeReader())
    with pytest.raises(ValueError):
        await history.scan(("BTC-EUR", "BTC-EUR"), start=START, end=NOW)


# Ledger integration.


async def open_entry(ledger: LiveTradingLedger) -> LiveOrder:
    order = await ledger.reserve_entry(*terms(), NOW)
    await ledger.mark_submitting(order.id, NOW)
    await link(ledger, order, "order-1", ExchangeStatus.NEW)
    return order


async def fill_count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(LiveFillRecord)) or 0


@pytest.mark.asyncio
async def test_trade_history_never_books_into_the_ledger(live_database: Sessions) -> None:
    # TASK-025D0, B-09: only Get order fills are booked, so trades cannot double-book.
    ledger = await armed(live_database)
    order = await open_entry(ledger)
    first = trade("fill-1", client=order.client_order_id)
    changed = trade("fill-1", client=order.client_order_id, amount="0.4")

    for page in (trades(first), trades(first), trades(changed)):
        report = await scan(ledger, FakeReader(trades=(page,)))
        assert report.unresolved_orders == (order.id,)
        assert report.outcome == ScanOutcome.INCOMPLETE

    assert await fill_count(live_database) == 0
    assert await incident_kinds(live_database) == []


@pytest.mark.asyncio
async def test_order_list_fill_is_booked_once(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    order = await open_entry(ledger)
    page = orders(view(order, ExchangeStatus.PARTIALLY_FILLED, order_fill("fill-1", "0.5")))

    for _ in range(2):
        await scan(ledger, FakeReader(orders=(page,)))

    assert await fill_count(live_database) == 1
    assert IncidentType.FILL_CONFLICT not in await incident_kinds(live_database)


@pytest.mark.asyncio
async def test_unknown_own_order_incident_is_idempotent_across_scans(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    page = trades(trade("fill-1", order_id="ghost-1"))

    for _ in range(2):
        report = await scan(ledger, FakeReader(trades=(page,)))
        assert report.outcome == ScanOutcome.UNKNOWN_OWN_ORDER

    assert await fill_count(live_database) == 0
    assert await incident_kinds(live_database) == [IncidentType.ORDER_CONFLICT]
    async with live_database() as session:
        state = await session.get_one(LiveStateRecord, 1)
        assert (state.status, state.block_reasons) == ("blocked", [IncidentType.ORDER_CONFLICT])


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_trade_for_a_never_submitted_order_blocks_and_keeps_the_reservation(
    live_database: Sessions, expired: bool
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    order = await ledger.reserve_entry(approval, spec, NOW)
    if expired:
        await ledger.release_expired_entry(order.id, approval.expires_at)
    page = trades(trade("fill-1", order_id="order-1", client=order.client_order_id))

    report = await scan(ledger, FakeReader(trades=(page,)))

    assert report.outcome == ScanOutcome.LEDGER_CONFLICT
    assert report.conflicts == (order.id,)
    assert await fill_count(live_database) == 0
    assert await incident_kinds(live_database) == [IncidentType.ORDER_CONFLICT]
    async with live_database() as session:
        state = await session.get_one(LiveStateRecord, 1)
        reservation = await session.get_one(LiveReservationRecord, order.id)
        stored = await session.get_one(LiveOrderRecord, order.id)
    assert (state.status, state.block_reasons) == ("blocked", [IncidentType.ORDER_CONFLICT])
    # The scanner never links, books or releases: status and reservation stay as they were.
    assert stored.status == ("expired" if expired else "prepared")
    assert stored.exchange_order_id is None
    assert reservation.status == ("released" if expired else "active")


@pytest.mark.asyncio
async def test_ledger_lookups_match_market_and_identity(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    order = await open_entry(ledger)

    found = await ledger.order_by_exchange_id("BTC-EUR", "order-1")
    assert found is not None
    assert (found.id, found.exchange_order_id, found.status) == (order.id, "order-1", "open")
    assert await ledger.order_by_exchange_id("ETH-EUR", "order-1") is None
    by_client = await ledger.order_by_client_id(order.client_order_id)
    assert by_client == found
    assert await ledger.order_by_client_id(uuid4()) is None
    assert await fill_count(live_database) == 0
