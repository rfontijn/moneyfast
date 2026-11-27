from decimal import Decimal

import pytest

from app.market_data.providers.bitvavo.order_book import (
    BookOutcome,
    Level,
    OrderBookSynchronizer,
)
from app.market_data.status import OrderBookSyncState


def lv(*levels: tuple[str, str]) -> tuple[Level, ...]:
    return tuple((Decimal(p), Decimal(q)) for p, q in levels)


BIDS = lv(("100", "1"), ("99", "2"), ("98", "3"))
ASKS = lv(("101", "1"), ("102", "2"), ("103", "3"))


def synced(
    nonce: int = 10, *, publish_depth: int = 2, snapshot_depth: int = 10
) -> OrderBookSynchronizer:
    book = OrderBookSynchronizer(publish_depth=publish_depth, snapshot_depth=snapshot_depth)
    book.begin_sync()
    assert book.apply_snapshot(nonce, 1_000, BIDS, ASKS).outcome is BookOutcome.APPLIED
    return book


def test_snapshot_produces_sorted_top_of_book() -> None:
    view = synced().view()

    assert view is not None
    assert view.nonce == 10
    assert view.bids == lv(("100", "1"), ("99", "2"))
    assert view.asks == lv(("101", "1"), ("102", "2"))


def test_deltas_update_add_and_remove_levels_with_zero_quantity() -> None:
    book = synced()

    result = book.apply_delta(
        11, 2_000, lv(("99", "0"), ("99.5", "4"), ("100.00", "1.5")), lv(("101", "0"))
    )

    assert result.outcome is BookOutcome.APPLIED
    view = book.view()
    assert view is not None
    assert view.bids == lv(("100", "1.5"), ("99.5", "4"))
    assert view.asks == lv(("102", "2"), ("103", "3"))
    assert view.timestamp_ns == 2_000


def test_removing_unknown_level_is_harmless() -> None:
    book = synced()

    assert book.apply_delta(11, 1, lv(("50", "0")), ()).outcome is BookOutcome.APPLIED


@pytest.mark.parametrize(
    ("nonce", "reason"),
    [(13, "nonce gap"), (10, "nonce did not increase"), (1, "nonce did not increase")],
)
def test_sequence_violations_require_resync(nonce: int, reason: str) -> None:
    book = synced()

    result = book.apply_delta(nonce, 1, (), ())

    assert result.outcome is BookOutcome.RESYNC_REQUIRED
    assert result.reason == reason
    assert result.expected_nonce == 11
    assert book.state is OrderBookSyncState.UNSYNCHRONIZED
    assert book.view() is None


def test_crossed_book_after_delta_requires_resync() -> None:
    book = synced()

    result = book.apply_delta(11, 1, lv(("101.5", "1")), ())

    assert result.outcome is BookOutcome.RESYNC_REQUIRED
    assert result.reason == "crossed or locked book"
    assert book.view() is None


def test_locked_book_requires_resync() -> None:
    book = synced()

    assert book.apply_delta(11, 1, lv(("101", "1")), ()).outcome is BookOutcome.RESYNC_REQUIRED


@pytest.mark.parametrize("level", [("0", "1"), ("-1", "1"), ("100", "-1")])
def test_invalid_delta_level_requires_resync(level: tuple[str, str]) -> None:
    book = synced()

    assert book.apply_delta(11, 1, lv(level), ()).outcome is BookOutcome.RESYNC_REQUIRED


@pytest.mark.parametrize(
    ("bids", "asks"),
    [
        (lv(("100", "1")), lv(("100", "1"))),
        (lv(("100", "0")), ASKS),
        (lv(("100", "1"), ("100.0", "2")), ASKS),
    ],
)
def test_invalid_snapshot_requires_resync(bids: tuple[Level, ...], asks: tuple[Level, ...]) -> None:
    book = OrderBookSynchronizer(publish_depth=1, snapshot_depth=10)
    book.begin_sync()

    assert book.apply_snapshot(1, 1, bids, asks).outcome is BookOutcome.RESYNC_REQUIRED
    assert book.state is OrderBookSyncState.UNSYNCHRONIZED


def test_deltas_are_ignored_until_synchronization_starts() -> None:
    book = OrderBookSynchronizer(publish_depth=1, snapshot_depth=10)

    assert book.apply_delta(1, 1, (), ()).outcome is BookOutcome.IGNORED
    assert book.apply_snapshot(1, 1, BIDS, ASKS).outcome is BookOutcome.IGNORED


def test_buffered_deltas_newer_than_snapshot_are_replayed() -> None:
    book = OrderBookSynchronizer(publish_depth=3, snapshot_depth=10)
    book.begin_sync()
    for nonce, bid in ((9, "97"), (10, "96"), (11, "95"), (12, "94")):
        assert book.apply_delta(nonce, nonce, lv((bid, "1")), ()).outcome is BookOutcome.BUFFERED

    result = book.apply_snapshot(10, 10, BIDS, ASKS)

    assert result.outcome is BookOutcome.APPLIED
    assert result.nonce == 12
    assert book.nonce == 12
    assert book.state is OrderBookSyncState.SYNCHRONIZED
    # Deltas 9 and 10 are already contained in the snapshot and must not be re-applied.
    assert book.apply_delta(13, 13, (), ()).outcome is BookOutcome.APPLIED
    view = book.view()
    assert view is not None
    assert Decimal("97") not in {price for price, _ in view.bids}


def test_gap_between_snapshot_and_buffer_requires_resync() -> None:
    book = OrderBookSynchronizer(publish_depth=1, snapshot_depth=10)
    book.begin_sync()
    book.apply_delta(13, 13, (), ())

    result = book.apply_snapshot(10, 10, BIDS, ASKS)

    assert result.outcome is BookOutcome.RESYNC_REQUIRED
    assert result.expected_nonce == 11
    assert book.view() is None


def test_buffer_overflow_requires_resync() -> None:
    book = OrderBookSynchronizer(publish_depth=1, snapshot_depth=10, max_buffer=2)
    book.begin_sync()
    book.apply_delta(1, 1, (), ())
    book.apply_delta(2, 1, (), ())

    assert book.apply_delta(3, 1, (), ()).outcome is BookOutcome.RESYNC_REQUIRED


def test_truncated_snapshot_ignores_levels_beyond_its_boundary() -> None:
    book = synced(publish_depth=2, snapshot_depth=3)

    book.apply_delta(11, 1, lv(("97", "5")), lv(("104", "5")))

    view = book.view()
    assert view is not None
    assert book.is_complete()
    book.apply_delta(12, 1, lv(("100", "0"), ("99", "0")), ())
    # Only 98 is known on the bid side; 97 lies beyond the snapshot boundary and is unknown.
    assert not book.is_complete()
    assert book.view() is None


def test_untruncated_shallow_book_is_complete() -> None:
    book = synced(publish_depth=2, snapshot_depth=10)

    book.apply_delta(11, 1, lv(("100", "0"), ("99", "0")), ())

    view = book.view()
    assert view is not None
    assert view.bids == lv(("98", "3"))


def test_reset_clears_state() -> None:
    book = synced()

    book.reset()

    assert book.state is OrderBookSyncState.UNSYNCHRONIZED
    assert book.nonce is None


def test_invalid_depth_configuration() -> None:
    with pytest.raises(ValueError):
        OrderBookSynchronizer(publish_depth=5, snapshot_depth=2)
