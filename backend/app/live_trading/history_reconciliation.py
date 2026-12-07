"""Read-only scan of the exchange order list and trade history through the LiveTradingLedger.

The scanner books missed fills of known local orders from the order list with ``record_fill``
and reports what it could not attribute. Trade history is discovery only (TASK-025D0, B-09):
its fill IDs are not proven equal to Get order fill IDs, so a trade of a known order is never
booked. It only asks the Get order reconciler to read that order again.

It never submits, amends or cancels orders, never imports external orders, never estimates
totals, never simulates a snapshot, never releases reservations and never resolves incidents.
Order totals are confirmed only by the Get order reconciler (TASK-025C1).

Pagination is fail-closed: the inclusivity of ``start``/``end``, the sort key and the retention
of Bitvavo's list endpoints are not confirmed, so a scan never reports complete coverage.
"""

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from app.domain.market.values import DomainModel, ExternalId, UtcDatetime
from app.live_trading.exchange import (
    ExchangeHistoryReader,
    ExchangeOrderPage,
    ExchangeOrderView,
    ExchangeTrade,
    ExchangeTradePage,
    OperatorId,
    ReadOutcome,
)
from app.live_trading.models import (
    IncidentType,
    LiveFill,
    LiveOrder,
    Market,
    OrderStatus,
    ReconciliationIncident,
)
from app.live_trading.reconciliation import (
    OrderReconciler,
    ReconciliationOutcome,
    ReconciliationReport,
)
from app.live_trading.service import LiveLedgerError

MILLISECOND = timedelta(milliseconds=1)
# Bitvavo Get trade history accepts a window of at most 24 hours.
TRADE_WINDOW = timedelta(hours=24)
MAX_WINDOWS = 31
MAX_PAGE_LIMIT = 1000
DEFAULT_MAX_PAGES = 50

_UTC: TypeAdapter[datetime] = TypeAdapter(UtcDatetime)
_OPERATOR: TypeAdapter[int] = TypeAdapter(OperatorId)
_TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED}
# Only these statuses are linked to an exchange order by the Get order reconciler.
_LINKABLE = {OrderStatus.SUBMITTING, OrderStatus.UNKNOWN}
logger = logging.getLogger(__name__)

FillKey = tuple[str, str, str]
Source = Literal["orders", "trades"]


class Coverage(StrEnum):
    # The last page was shorter than the limit. Bitvavo's boundary semantics are not
    # confirmed, so this is never presented as guaranteed complete coverage.
    EXHAUSTED_UNCONFIRMED = "exhausted_unconfirmed"
    # Coverage could not be shown: a repeated page, no progress, a full page with a single
    # timestamp, or the page limit was reached. No ID-cursor fallback is attempted.
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    # Not read because a rate limit stopped the scan.
    SKIPPED = "skipped"


class ScanOutcome(StrEnum):
    COMPLETED_UNCONFIRMED = "completed_unconfirmed"
    INCOMPLETE = "incomplete"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    INVALID_PAYLOAD = "invalid_payload"
    UNKNOWN_OWN_ORDER = "unknown_own_order"
    LEDGER_CONFLICT = "ledger_conflict"


class WindowScan(DomainModel):
    source: Source
    market: Market
    start: UtcDatetime
    end: UtcDatetime
    pages: int = 0
    fetched: int = 0
    # Fills offered to the ledger; identical repeats are no-ops there.
    processed: int = 0
    # Trades of known orders, not booked: the order is left to the Get order reconciler.
    rechecked: int = 0
    # Identical repeats of a trade within this scan (overlapping pages or windows).
    deduplicated: int = 0
    # Not booked: an identity conflict, an unknown own order or a ledger rejection.
    rejected: int = 0
    # Not attributable to ScalpAI: never imported.
    external: int = 0
    coverage: Coverage
    failure: ReadOutcome | None = None


class UnknownOwnOrder(DomainModel):
    market: Market
    exchange_order_id: ExternalId


class HistoryScanReport(DomainModel):
    outcome: ScanOutcome
    windows: tuple[WindowScan, ...]
    unknown_own_orders: tuple[UnknownOwnOrder, ...] = ()
    # Local orders the Get order reconciler must still link or confirm: matched only by client
    # order ID, or seen in trade history while not yet reconciled.
    unresolved_orders: tuple[UUID, ...] = ()
    conflicts: tuple[UUID, ...] = ()
    confirmation: ReconciliationReport | None = None


class HistoryLedger(Protocol):
    """The only ledger operations the scanner may use."""

    async def order_by_exchange_id(
        self, market: str, exchange_order_id: str
    ) -> LiveOrder | None: ...

    async def order_by_client_id(self, client_order_id: UUID) -> LiveOrder | None: ...

    async def record_fill(self, fill: LiveFill, now: datetime) -> None: ...

    async def open_incident_once(self, incident: ReconciliationIncident) -> bool: ...


def trade_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Split [start, end] newest first into windows of at most 24 hours.

    Adjacent windows overlap by one millisecond, so a boundary trade is covered whether the
    exchange treats ``start`` and ``end`` as inclusive or exclusive. Overlaps are deduplicated.
    """
    start = _UTC.validate_python(start, strict=True)
    end = _UTC.validate_python(end, strict=True)
    if start.microsecond % 1000 or end.microsecond % 1000:
        raise ValueError("scan bounds must be whole milliseconds")
    if start > end:
        raise ValueError("start must not be after end")
    windows: list[tuple[datetime, datetime]] = []
    window_end = end
    while True:
        window_start = max(start, window_end - TRADE_WINDOW)
        windows.append((window_start, window_end))
        if window_start == start:
            return windows
        if len(windows) == MAX_WINDOWS:
            raise ValueError(f"a scan covers at most {MAX_WINDOWS} trade windows")
        window_end = window_start + MILLISECOND


def _key(fill: LiveFill) -> FillKey:
    return (fill.market, fill.exchange_order_id, fill.fill_id)


class _Counts:
    def __init__(self) -> None:
        self.processed = 0
        self.rechecked = 0
        self.deduplicated = 0
        self.rejected = 0
        self.external = 0


class _Scan:
    """Mutable bookkeeping of one scan."""

    def __init__(self) -> None:
        # Trade-history fills seen in this scan, for overlap deduplication.
        self.trades: dict[FillKey, LiveFill] = {}
        self.unknown: dict[tuple[str, str], None] = {}
        self.unresolved: dict[UUID, None] = {}
        self.conflicts: dict[UUID, None] = {}
        self.ledger_conflict = False


def _window(
    source: Source,
    market: str,
    start: datetime,
    end: datetime,
    counts: _Counts,
    *,
    pages: int,
    fetched: int,
    coverage: Coverage,
    failure: ReadOutcome | None = None,
) -> WindowScan:
    return WindowScan(
        source=source,
        market=market,
        start=start,
        end=end,
        pages=pages,
        fetched=fetched,
        processed=counts.processed,
        rechecked=counts.rechecked,
        deduplicated=counts.deduplicated,
        rejected=counts.rejected,
        external=counts.external,
        coverage=coverage,
        failure=failure,
    )


def _skipped(source: Source, market: str, start: datetime, end: datetime) -> WindowScan:
    counts = _Counts()
    return _window(
        source, market, start, end, counts, pages=0, fetched=0, coverage=Coverage.SKIPPED
    )


class HistoryScanner:
    def __init__(
        self,
        ledger: HistoryLedger,
        reader: ExchangeHistoryReader,
        clock: Callable[[], datetime],
        *,
        operator_id: int,
        confirmer: OrderReconciler | None = None,
        page_limit: int = MAX_PAGE_LIMIT,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        # The ScalpAI Bitvavo operatorId is injected by the caller; there is no setting.
        self._operator_id = _OPERATOR.validate_python(operator_id, strict=True)
        if type(page_limit) is not int or not 1 <= page_limit <= MAX_PAGE_LIMIT:
            raise ValueError(f"page_limit must be between 1 and {MAX_PAGE_LIMIT}")
        if type(max_pages) is not int or max_pages < 1:
            raise ValueError("max_pages must be positive")
        self._ledger = ledger
        self._reader = reader
        self._clock = clock
        self._confirmer = confirmer
        self._limit = page_limit
        self._max_pages = max_pages

    def __repr__(self) -> str:
        return f"HistoryScanner(page_limit={self._limit}, max_pages={self._max_pages})"

    async def scan(
        self, markets: Sequence[str], *, start: datetime, end: datetime
    ) -> HistoryScanReport:
        """Scan the order list and the trade history of each market. 429 stops the scan."""
        windows = trade_windows(start, end)
        if len(set(markets)) != len(markets):
            raise ValueError("markets must be unique")
        scan = _Scan()
        results: list[WindowScan] = []
        stopped = False
        for market in markets:
            if stopped:
                result = _skipped("orders", market, start, end)
            else:
                result = await self._scan_orders(scan, market, start, end)
            results.append(result)
            stopped = stopped or result.failure == ReadOutcome.RATE_LIMITED
            for low, high in windows:
                if stopped:
                    result = _skipped("trades", market, low, high)
                else:
                    result = await self._scan_trades(scan, market, low, high)
                results.append(result)
                stopped = stopped or result.failure == ReadOutcome.RATE_LIMITED
        confirmation: ReconciliationReport | None = None
        if not stopped and self._confirmer is not None:
            # Booked fills on terminal orders set totals_pending: only Get order snapshots
            # observed after the booking may confirm the totals.
            confirmation = await self._confirmer.run_cycle()
        return HistoryScanReport(
            outcome=_outcome(results, scan, confirmation),
            windows=tuple(results),
            unknown_own_orders=tuple(
                UnknownOwnOrder(market=market, exchange_order_id=order_id)
                for market, order_id in scan.unknown
            ),
            unresolved_orders=tuple(scan.unresolved),
            conflicts=tuple(scan.conflicts),
            confirmation=confirmation,
        )

    async def _scan_orders(
        self, scan: _Scan, market: str, start: datetime, end: datetime
    ) -> WindowScan:
        """Read one order-list page. A full page cannot be continued safely: incomplete."""
        counts = _Counts()
        try:
            page = await self._reader.get_orders(market, limit=self._limit, start=start, end=end)
        except ValueError:
            page = ExchangeOrderPage(outcome=ReadOutcome.UNAVAILABLE)
        if page.outcome != ReadOutcome.FOUND:
            return _window(
                "orders",
                market,
                start,
                end,
                counts,
                pages=1,
                fetched=0,
                coverage=Coverage.FAILED,
                failure=page.outcome,
            )
        counts.external = len(page.external_order_ids)
        for view in page.orders:
            await self._order(scan, view, counts)
        fetched = len(page.orders) + len(page.external_order_ids)
        full = fetched >= self._limit
        return _window(
            "orders",
            market,
            start,
            end,
            counts,
            pages=1,
            fetched=fetched,
            coverage=Coverage.INCOMPLETE if full else Coverage.EXHAUSTED_UNCONFIRMED,
        )

    async def _order(self, scan: _Scan, view: ExchangeOrderView, counts: _Counts) -> None:
        local = await self._ledger.order_by_exchange_id(view.market, view.exchange_order_id)
        if local is None:
            linked = await self._ledger.order_by_client_id(view.client_order_id)
            if linked is None:
                # Get orders carries no operatorId: an unmatched order is never attributed.
                counts.external += 1
            elif await self._client_match(scan, linked, view.market, view.exchange_order_id):
                counts.rejected += 1
            return
        if view.client_order_id != local.client_order_id:
            await self._conflict(scan, local, "Exchange order list reports another client ID")
            counts.rejected += 1
            return
        if (
            local.status in _TERMINAL
            and not local.totals_pending
            and view.status.value != local.status.value
        ):
            # A reconciled terminal order is not revisited by the Get order reconciler.
            await self._conflict(scan, local, "Exchange order list contradicts a closed order")
            counts.rejected += 1
            return
        for fill in view.fills:
            await self._book(scan, fill, counts)

    async def _scan_trades(
        self, scan: _Scan, market: str, start: datetime, end: datetime
    ) -> WindowScan:
        """Paginate one window backwards in time; stop fail-closed when progress is unproven."""
        counts = _Counts()
        pages = fetched = 0
        page_end = end
        coverage = Coverage.INCOMPLETE
        failure: ReadOutcome | None = None
        while pages < self._max_pages:
            try:
                page = await self._reader.get_trade_history(
                    market, limit=self._limit, start=start, end=page_end
                )
            except ValueError:
                page = ExchangeTradePage(outcome=ReadOutcome.UNAVAILABLE)
            pages += 1
            if page.outcome != ReadOutcome.FOUND:
                coverage, failure = Coverage.FAILED, page.outcome
                break
            times = [trade.fill.executed_at for trade in page.trades]
            if times != sorted(times, reverse=True) or any(
                not start <= moment <= page_end for moment in times
            ):
                # Newest-first order within the bounds is what makes time pagination lossless.
                coverage, failure = Coverage.FAILED, ReadOutcome.INVALID_PAYLOAD
                break
            fetched += len(page.trades)
            fresh = 0
            for trade in page.trades:
                key = _key(trade.fill)
                if scan.trades.get(key) == trade.fill:
                    counts.deduplicated += 1
                    continue
                # A changed repeat is offered again, so the ledger flags it as a conflict.
                fresh += 1
                scan.trades[key] = trade.fill
                await self._trade(scan, trade, counts)
            if len(page.trades) < self._limit:
                coverage = Coverage.EXHAUSTED_UNCONFIRMED
                break
            # The next end is the oldest timestamp plus one millisecond: lossless whether
            # ``end`` is inclusive or exclusive. Without progress, stop instead of guessing.
            next_end = times[-1] + MILLISECOND
            if not fresh or times[0] == times[-1] or next_end >= page_end:
                break
            page_end = next_end
        return _window(
            "trades",
            market,
            start,
            end,
            counts,
            pages=pages,
            fetched=fetched,
            coverage=coverage,
            failure=failure,
        )

    async def _trade(self, scan: _Scan, trade: ExchangeTrade, counts: _Counts) -> None:
        fill = trade.fill
        local = await self._ledger.order_by_exchange_id(fill.market, fill.exchange_order_id)
        if local is not None:
            if trade.client_order_id not in {None, local.client_order_id}:
                await self._conflict(scan, local, "Exchange trade reports another client ID")
                counts.rejected += 1
                return
            self._recheck(scan, local)
            counts.rechecked += 1
            return
        if trade.client_order_id is not None:
            linked = await self._ledger.order_by_client_id(trade.client_order_id)
            if linked is not None:
                if await self._client_match(scan, linked, fill.market, fill.exchange_order_id):
                    counts.rejected += 1
                return
        if trade.operator_id == self._operator_id:
            await self._unknown_own_order(scan, fill.market, fill.exchange_order_id)
            counts.rejected += 1
            return
        counts.external += 1

    async def _client_match(
        self, scan: _Scan, local: LiveOrder, market: str, exchange_order_id: str
    ) -> bool:
        """A local client ID without the exchange identity. Returns whether it conflicts."""
        if local.market != market or local.exchange_order_id is not None:
            await self._conflict(scan, local, "Exchange order identity differs for a client ID")
            return True
        if local.status not in _LINKABLE:
            # Prepared or released orders are never linked by the Get order reconciler, so
            # exchange evidence for them must block instead of waiting for a link.
            await self._conflict(scan, local, "Exchange reports an unsubmitted local order")
            return True
        # The Get order reconciler links the identity; nothing is booked here.
        scan.unresolved[local.id] = None
        return False

    @staticmethod
    def _recheck(scan: _Scan, local: LiveOrder) -> None:
        """Leave a trade of a known order to the Get order reconciler; never book it.

        A reconciled terminal order already matched its Get order totals, which a later
        trade cannot change, so it is not revisited. Any other order must be confirmed by
        the reconciler in this scan, or the scan is incomplete.
        """
        if local.status in _TERMINAL and not local.totals_pending:
            return
        scan.unresolved[local.id] = None

    async def _book(self, scan: _Scan, fill: LiveFill, counts: _Counts) -> None:
        try:
            await self._ledger.record_fill(fill, self._clock())
        except LiveLedgerError as error:
            # Ledger errors carry fixed texts; credentials never reach the ledger.
            logger.warning("history fill rejected by the ledger: %s", error)
            scan.ledger_conflict = True
            counts.rejected += 1
            return
        counts.processed += 1

    async def _conflict(self, scan: _Scan, local: LiveOrder, description: str) -> None:
        scan.conflicts[local.id] = None
        await self._incident(scan, description, order_id=local.id)

    async def _unknown_own_order(self, scan: _Scan, market: str, exchange_order_id: str) -> None:
        if (market, exchange_order_id) in scan.unknown:
            return
        scan.unknown[(market, exchange_order_id)] = None
        # The text identifies the order, which makes the incident idempotent across scans.
        await self._incident(scan, f"Unknown own exchange order {market} {exchange_order_id}")

    async def _incident(
        self, scan: _Scan, description: str, *, order_id: UUID | None = None
    ) -> None:
        try:
            await self._ledger.open_incident_once(
                ReconciliationIncident(
                    id=uuid4(),
                    kind=IncidentType.ORDER_CONFLICT,
                    order_id=order_id,
                    description=description,
                    opened_at=self._clock(),
                )
            )
        except LiveLedgerError as error:
            logger.warning("history incident rejected by the ledger: %s", error)
            scan.ledger_conflict = True


def _outcome(
    results: Sequence[WindowScan], scan: _Scan, confirmation: ReconciliationReport | None
) -> ScanOutcome:
    failures = {result.failure for result in results}
    confirmed = () if confirmation is None else confirmation.results
    if ReadOutcome.RATE_LIMITED in failures or any(
        item.outcome == ReconciliationOutcome.RATE_LIMITED for item in confirmed
    ):
        return ScanOutcome.RATE_LIMITED
    if scan.ledger_conflict or scan.conflicts:
        return ScanOutcome.LEDGER_CONFLICT
    if scan.unknown:
        return ScanOutcome.UNKNOWN_OWN_ORDER
    if ReadOutcome.INVALID_PAYLOAD in failures:
        return ScanOutcome.INVALID_PAYLOAD
    if ReadOutcome.UNAVAILABLE in failures:
        return ScanOutcome.UNAVAILABLE
    reconciled = {
        item.order_id for item in confirmed if item.outcome == ReconciliationOutcome.RECONCILED
    }
    if (
        any(result.coverage != Coverage.EXHAUSTED_UNCONFIRMED for result in results)
        or any(item.outcome != ReconciliationOutcome.RECONCILED for item in confirmed)
        or any(order_id not in reconciled for order_id in scan.unresolved)
    ):
        return ScanOutcome.INCOMPLETE
    return ScanOutcome.COMPLETED_UNCONFIRMED
