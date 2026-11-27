"""Local Bitvavo order book maintained from a snapshot plus nonce-ordered deltas.

Protocol (Bitvavo docs, FAQ and observed behaviour):

* The ``book`` channel only sends deltas: ``[price, size]`` per changed level,
  where size ``"0"`` removes the level. Levels inside one delta are unordered.
* Every delta carries a ``nonce`` that increments by exactly one. The nonce may
  reset when the matching engine restarts, without a disconnect, so any nonce
  other than ``previous + 1`` means the local book can no longer be trusted.
* A snapshot (``getBook``) carries the nonce of the last delta it contains.

Synchronization: buffer deltas, request a snapshot, drop buffered deltas with
``nonce <= snapshot nonce``, then require a contiguous sequence. Any gap,
invalid level or crossed book resets the state and requires a new snapshot.

A snapshot is limited to ``snapshot_depth`` levels per side. When a side is
truncated, only levels at or better than the worst snapshot level are known;
deltas beyond that boundary are ignored, and a book whose known levels fall
below the publish depth is reported as incomplete instead of being published.
"""

import heapq
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from app.market_data.status import OrderBookSyncState

Level = tuple[Decimal, Decimal]


class BookOutcome(StrEnum):
    IGNORED = "ignored"
    BUFFERED = "buffered"
    APPLIED = "applied"
    RESYNC_REQUIRED = "resync_required"


@dataclass(frozen=True, slots=True)
class BookResult:
    outcome: BookOutcome
    reason: str | None = None
    expected_nonce: int | None = None
    nonce: int | None = None


@dataclass(frozen=True, slots=True)
class BookView:
    nonce: int
    timestamp_ns: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]


@dataclass(slots=True)
class _Delta:
    nonce: int
    timestamp_ns: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]


@dataclass(slots=True)
class _Book:
    bids: dict[Decimal, Decimal] = field(default_factory=dict)
    asks: dict[Decimal, Decimal] = field(default_factory=dict)
    bid_floor: Decimal | None = None
    ask_ceiling: Decimal | None = None


class _InvalidBook(Exception):
    pass


def _apply_side(
    levels: tuple[Level, ...],
    side: dict[Decimal, Decimal],
    is_outside: Callable[[Decimal], bool],
) -> None:
    for price, size in levels:
        if price <= 0 or size < 0:
            raise _InvalidBook("delta contains an invalid level")
        if is_outside(price):
            # Beyond a truncated snapshot's boundary the local book has no state.
            continue
        if size == 0:
            side.pop(price, None)
        else:
            side[price] = size


class OrderBookSynchronizer:
    def __init__(self, *, publish_depth: int, snapshot_depth: int, max_buffer: int = 2000) -> None:
        if not 1 <= publish_depth <= snapshot_depth:
            raise ValueError("publish_depth must be between 1 and snapshot_depth")
        self._publish_depth = publish_depth
        self._snapshot_depth = snapshot_depth
        self._max_buffer = max_buffer
        self._state = OrderBookSyncState.UNSYNCHRONIZED
        self._buffer: list[_Delta] = []
        self._book = _Book()
        self._nonce: int | None = None
        self._timestamp_ns: int | None = None

    @property
    def state(self) -> OrderBookSyncState:
        return self._state

    @property
    def nonce(self) -> int | None:
        return self._nonce

    def reset(self) -> None:
        self._state = OrderBookSyncState.UNSYNCHRONIZED
        self._buffer.clear()
        self._book = _Book()
        self._nonce = None
        self._timestamp_ns = None

    def begin_sync(self) -> None:
        """Start buffering deltas until a snapshot arrives."""
        self.reset()
        self._state = OrderBookSyncState.AWAITING_SNAPSHOT

    def apply_delta(
        self, nonce: int, timestamp_ns: int, bids: tuple[Level, ...], asks: tuple[Level, ...]
    ) -> BookResult:
        if self._state is OrderBookSyncState.UNSYNCHRONIZED:
            return BookResult(BookOutcome.IGNORED, "not synchronizing", nonce=nonce)
        delta = _Delta(nonce, timestamp_ns, bids, asks)
        if self._state is OrderBookSyncState.AWAITING_SNAPSHOT:
            if len(self._buffer) >= self._max_buffer:
                return self._fail("delta buffer overflow while awaiting snapshot", nonce=nonce)
            self._buffer.append(delta)
            return BookResult(BookOutcome.BUFFERED, nonce=nonce)

        assert self._nonce is not None
        expected = self._nonce + 1
        if nonce != expected:
            reason = "nonce gap" if nonce > expected else "nonce did not increase"
            return self._fail(reason, expected=expected, nonce=nonce)
        try:
            self._apply(delta)
            self._validate()
        except _InvalidBook as exc:
            return self._fail(str(exc), nonce=nonce)
        return BookResult(BookOutcome.APPLIED, nonce=nonce)

    def apply_snapshot(
        self, nonce: int, timestamp_ns: int, bids: tuple[Level, ...], asks: tuple[Level, ...]
    ) -> BookResult:
        if self._state is not OrderBookSyncState.AWAITING_SNAPSHOT:
            return BookResult(BookOutcome.IGNORED, "no snapshot expected", nonce=nonce)
        book = _Book()
        try:
            for side, levels in ((book.bids, bids), (book.asks, asks)):
                for price, size in levels:
                    if price <= 0 or size <= 0:
                        raise _InvalidBook("snapshot contains a non-positive level")
                    if price in side:
                        raise _InvalidBook("snapshot contains a duplicate price level")
                    side[price] = size
            if len(bids) >= self._snapshot_depth:
                book.bid_floor = min(book.bids)
            if len(asks) >= self._snapshot_depth:
                book.ask_ceiling = max(book.asks)
        except _InvalidBook as exc:
            return self._fail(str(exc), nonce=nonce)

        buffered = sorted(
            (delta for delta in self._buffer if delta.nonce > nonce), key=lambda d: d.nonce
        )
        self._buffer.clear()
        self._book = book
        self._nonce = nonce
        self._timestamp_ns = timestamp_ns
        try:
            self._validate()
            for delta in buffered:
                if delta.nonce != self._nonce + 1:
                    return self._fail(
                        "buffered deltas do not continue the snapshot",
                        expected=self._nonce + 1,
                        nonce=delta.nonce,
                    )
                self._apply(delta)
                self._validate()
        except _InvalidBook as exc:
            return self._fail(str(exc), nonce=self._nonce)
        self._state = OrderBookSyncState.SYNCHRONIZED
        return BookResult(BookOutcome.APPLIED, nonce=self._nonce)

    def view(self) -> BookView | None:
        """Top-of-book levels, or None when the book is not synchronized or incomplete."""
        if self._state is not OrderBookSyncState.SYNCHRONIZED or not self.is_complete():
            return None
        assert self._nonce is not None and self._timestamp_ns is not None
        bids = heapq.nlargest(self._publish_depth, self._book.bids.items())
        asks = heapq.nsmallest(self._publish_depth, self._book.asks.items())
        return BookView(self._nonce, self._timestamp_ns, tuple(bids), tuple(asks))

    def is_complete(self) -> bool:
        """False when a truncated side no longer holds enough known levels to publish."""
        book = self._book
        return not (
            (book.bid_floor is not None and len(book.bids) < self._publish_depth)
            or (book.ask_ceiling is not None and len(book.asks) < self._publish_depth)
        )

    def _apply(self, delta: _Delta) -> None:
        book = self._book
        _apply_side(
            delta.bids,
            book.bids,
            lambda price: book.bid_floor is not None and price < book.bid_floor,
        )
        _apply_side(
            delta.asks,
            book.asks,
            lambda price: book.ask_ceiling is not None and price > book.ask_ceiling,
        )
        self._nonce = delta.nonce
        self._timestamp_ns = delta.timestamp_ns

    def _validate(self) -> None:
        if self._book.bids and self._book.asks and max(self._book.bids) >= min(self._book.asks):
            raise _InvalidBook("crossed or locked book")

    def _fail(
        self, reason: str, *, expected: int | None = None, nonce: int | None = None
    ) -> BookResult:
        self.reset()
        return BookResult(BookOutcome.RESYNC_REQUIRED, reason, expected_nonce=expected, nonce=nonce)
