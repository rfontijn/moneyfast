"""Bitvavo adapter tests with an in-memory transport; no network is used."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from app.domain.market import DataQualityStatus, Instrument, MarketType
from app.market_data.backoff import BackoffPolicy
from app.market_data.channels import MarketDataChannel
from app.market_data.events import (
    MarketDataEvent,
    OrderBookUpdated,
    TickerReceived,
    TradeReceived,
    TradeStreamState,
    TradeStreamStatusChanged,
)
from app.market_data.instrument_resolver import ResolvedMarkets
from app.market_data.providers.bitvavo import BitvavoAdapterConfig, BitvavoMarketDataAdapter
from app.market_data.status import (
    ConnectionState,
    MarketStatus,
    OrderBookSyncState,
    SubscriptionState,
)
from app.market_data.transport import TransportError, TransportRateLimitedError

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
T0_MS = 1767607200000
CHANNEL_NAMES = ("ticker24h", "trades", "book")

pytestmark = pytest.mark.asyncio

BTC = Instrument(
    symbol="BTC-EUR", base_asset="BTC", quote_asset="EUR", market_type=MarketType.CRYPTO_SPOT
)
ETH = Instrument(
    symbol="ETH-EUR", base_asset="ETH", quote_asset="EUR", market_type=MarketType.CRYPTO_SPOT
)


# -- fakes ------------------------------------------------------------------------------


class FakeConnection:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def receive(self) -> str:
        item = await self._incoming.get()
        if item is None:
            from app.market_data.transport import TransportClosedError

            raise TransportClosedError("closed by test")
        return item

    async def close(self) -> None:
        self.closed = True

    def push(self, payload: dict[str, Any] | str) -> None:
        self._incoming.put_nowait(payload if isinstance(payload, str) else json.dumps(payload))

    def disconnect(self) -> None:
        self._incoming.put_nowait(None)

    def sent_actions(self, action: str) -> list[dict[str, Any]]:
        return [message for message in self.sent if message["action"] == action]


class FakeTransport:
    """Returns scripted connections or errors; hangs once the script is exhausted."""

    def __init__(self, *script: FakeConnection | BaseException) -> None:
        self.script = list(script)
        self.attempts = 0
        self.urls: list[str] = []
        self.connect_cancelled = False

    async def connect(self, url: str) -> FakeConnection:
        self.attempts += 1
        self.urls.append(url)
        if not self.script:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.connect_cancelled = True
                raise
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeResolver:
    def __init__(
        self, instruments: dict[str, Instrument] | None = None, error: Exception | None = None
    ) -> None:
        self.instruments = {"BTC-EUR": BTC} if instruments is None else instruments
        self.error = error
        self.calls = 0

    async def resolve(self, source: str, external_ids: tuple[str, ...]) -> ResolvedMarkets:
        self.calls += 1
        assert source == "bitvavo"
        if self.error is not None:
            raise self.error
        found = {m: self.instruments[m] for m in external_ids if m in self.instruments}
        return ResolvedMarkets(found, tuple(m for m in external_ids if m not in found))


class Recorder:
    def __init__(self) -> None:
        self.events: list[MarketDataEvent] = []

    def publish(self, event: MarketDataEvent) -> None:
        self.events.append(event)

    def of[E](self, kind: type[E]) -> list[E]:
        return [event for event in self.events if isinstance(event, kind)]


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class Harness:
    def __init__(
        self,
        transport: FakeTransport,
        resolver: FakeResolver | None = None,
        *,
        block_sleep: bool = False,
        **overrides: Any,
    ) -> None:
        config = BitvavoAdapterConfig(
            markets=("BTC-EUR",),
            idle_timeout=0,
            subscription_timeout=5,
            snapshot_timeout=5,
            resync_min_interval=0,
            order_book_depth=2,
            snapshot_depth=10,
            backoff=BackoffPolicy(initial_delay=1, max_delay=8, multiplier=2),
        )
        self.config = replace(config, **overrides)
        self.transport = transport
        self.resolver = resolver or FakeResolver()
        self.recorder = Recorder()
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.block_sleep = block_sleep
        self.adapter = BitvavoMarketDataAdapter(
            self.config,
            transport=transport,
            resolver=self.resolver,
            publisher=self.recorder,
            clock=self.clock,
            sleep=self._sleep,
            random_fn=lambda: 0.5,
        )

    async def _sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        if self.block_sleep:
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    def market(self, external_id: str = "BTC-EUR") -> MarketStatus:
        return next(m for m in self.adapter.status().markets if m.external_id == external_id)

    def quality(
        self, channel: MarketDataChannel, external_id: str = "BTC-EUR"
    ) -> DataQualityStatus:
        status = next(c for c in self.market(external_id).channels if c.channel is channel)
        return status.quality.status


async def eventually(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


def subscribed(*markets: str, channels: tuple[str, ...] = CHANNEL_NAMES) -> dict[str, Any]:
    return {"event": "subscribed", "subscriptions": {name: list(markets) for name in channels}}


def ticker(market: str = "BTC-EUR", ts: int = T0_MS, last: str = "56000") -> dict[str, Any]:
    return {
        "event": "ticker24h",
        "data": [
            {
                "market": market,
                "timestamp": ts,
                "open": "55000",
                "last": last,
                "volume": "10.5",
                "bid": "55999",
                "ask": "56001",
            }
        ],
    }


def trade(trade_id: str = "t-1", ts: int = T0_MS, market: str = "BTC-EUR") -> dict[str, Any]:
    return {
        "event": "trade",
        "id": trade_id,
        "amount": "0.5",
        "price": "56000",
        "timestamp": ts,
        "market": market,
        "side": "buy",
    }


def delta(
    nonce: int, bids: list[list[str]] | None = None, asks: list[list[str]] | None = None
) -> dict[str, Any]:
    return {
        "event": "book",
        "market": "BTC-EUR",
        "nonce": nonce,
        "bids": bids or [],
        "asks": asks or [],
        "timestamp": T0_MS * 1_000_000 + nonce,
    }


def snapshot(request_id: int, nonce: int, market: str = "BTC-EUR") -> dict[str, Any]:
    return {
        "action": "getBook",
        "requestId": request_id,
        "response": {
            "market": market,
            "nonce": nonce,
            "bids": [["100", "1"], ["99", "2"], ["98", "3"]],
            "asks": [["101", "1"], ["102", "2"]],
            "timestamp": T0_MS * 1_000_000,
        },
    }


async def connect_and_sync(h: Harness, connection: FakeConnection, nonce: int = 10) -> int:
    await h.adapter.start()
    await eventually(lambda: len(connection.sent_actions("subscribe")) == 1)
    connection.push(subscribed("BTC-EUR"))
    await eventually(lambda: len(connection.sent_actions("getBook")) == 1)
    request_id = int(connection.sent_actions("getBook")[0]["requestId"])
    connection.push(snapshot(request_id, nonce))
    await eventually(lambda: h.market().order_book is OrderBookSyncState.SYNCHRONIZED)
    return request_id


@pytest_asyncio.fixture
async def cleanup() -> Any:
    harnesses: list[Harness] = []
    yield harnesses
    for harness in harnesses:
        await harness.adapter.stop()


# -- connection and subscriptions --------------------------------------------------------


async def test_connects_and_subscribes_one_market_at_a_time(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(
        FakeTransport(connection),
        FakeResolver({"BTC-EUR": BTC, "ETH-EUR": ETH}),
        markets=("BTC-EUR", "ETH-EUR"),
    )
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)

    assert h.transport.urls == ["wss://ws.bitvavo.com/v2/"]
    assert h.adapter.state is ConnectionState.SUBSCRIBING
    assert connection.sent[0] == {
        "action": "subscribe",
        "channels": [{"name": name, "markets": ["BTC-EUR"]} for name in CHANNEL_NAMES],
    }
    connection.push(subscribed("BTC-EUR"))
    await eventually(lambda: len(connection.sent_actions("subscribe")) == 2)
    assert connection.sent_actions("subscribe")[1]["channels"][0]["markets"] == ["ETH-EUR"]
    connection.push(subscribed("BTC-EUR", "ETH-EUR"))
    await eventually(lambda: h.adapter.state is ConnectionState.CONNECTED)

    status = h.adapter.status()
    assert status.last_subscription_at == T0
    assert status.connected_since == T0
    assert [m.subscription for m in status.markets] == [SubscriptionState.SUBSCRIBED] * 2
    assert [m.instrument_id for m in status.markets] == [BTC.id, ETH.id]


async def test_only_enabled_channels_are_subscribed(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), channels=frozenset({MarketDataChannel.TRADES}))
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)
    connection.push(subscribed("BTC-EUR", channels=("trades",)))
    await eventually(lambda: h.adapter.state is ConnectionState.CONNECTED)

    assert connection.sent[0]["channels"] == [{"name": "trades", "markets": ["BTC-EUR"]}]
    assert connection.sent_actions("getBook") == []
    assert [c.channel for c in h.market().channels] == [MarketDataChannel.TRADES]
    assert h.market().order_book is None


async def test_rejected_market_does_not_block_other_markets(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(
        FakeTransport(connection),
        FakeResolver({"BTC-EUR": BTC, "ETH-EUR": ETH}),
        markets=("ETH-EUR", "BTC-EUR"),
    )
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent_actions("subscribe")) == 1)
    connection.push({"action": "subscribe", "errorCode": 205, "error": "market parameter invalid"})
    await eventually(lambda: len(connection.sent_actions("subscribe")) == 2)
    connection.push(subscribed("BTC-EUR"))
    await eventually(lambda: h.adapter.state is ConnectionState.CONNECTED)

    assert h.market("ETH-EUR").subscription is SubscriptionState.REJECTED
    assert h.market("BTC-EUR").subscription is SubscriptionState.SUBSCRIBED
    assert h.adapter.status().diagnostics.provider_errors == 1


async def test_unconfirmed_channel_marks_market_rejected(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection, FakeConnection()))
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)
    connection.push(subscribed("BTC-EUR", channels=("ticker24h",)))

    # No market is subscribed, so the adapter reconnects instead of idling.
    await eventually(lambda: h.adapter.status().last_error == "no_subscriptions_accepted")
    assert h.market().subscription in (SubscriptionState.REJECTED, SubscriptionState.PENDING)


async def test_unknown_and_inactive_markets_are_not_subscribed(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    inactive = Instrument(
        symbol="XRP-EUR",
        base_asset="XRP",
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
        is_active=False,
    )
    h = Harness(
        FakeTransport(connection),
        FakeResolver({"BTC-EUR": BTC, "XRP-EUR": inactive}),
        markets=("ETH-EUR", "XRP-EUR", "BTC-EUR"),
    )
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)

    assert connection.sent[0]["channels"][0]["markets"] == ["BTC-EUR"]
    assert h.market("ETH-EUR").subscription is SubscriptionState.UNKNOWN_MARKET
    assert h.market("ETH-EUR").instrument_id is None
    assert h.market("XRP-EUR").subscription is SubscriptionState.INACTIVE_INSTRUMENT


async def test_no_mapped_markets_backs_off_without_connecting(cleanup: list[Harness]) -> None:
    h = Harness(FakeTransport(), FakeResolver({}))
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(h.sleeps) >= 3)

    assert h.transport.attempts == 0
    assert h.adapter.status().last_error == "no_mapped_markets"
    assert h.sleeps[:3] == [0.75, 1.5, 3.0]


async def test_resolution_failure_is_retried(cleanup: list[Harness]) -> None:
    h = Harness(FakeTransport(), FakeResolver(error=OSError("database down")))
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: h.resolver.calls >= 2)

    assert h.adapter.status().last_error == "instrument_resolution_failed"


# -- market data events -----------------------------------------------------------------


async def test_ticker_and_trade_events_are_published(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)

    connection.push(ticker())
    connection.push(trade())
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)

    (ticker_event,) = h.recorder.of(TickerReceived)
    assert ticker_event.ticker.instrument_id == BTC.id
    assert str(ticker_event.ticker.last_price) == "56000"
    assert ticker_event.received_at == T0
    (trade_event,) = h.recorder.of(TradeReceived)
    assert trade_event.trade.trade_id == "t-1"
    assert trade_event.trade.timestamp == T0


async def test_duplicate_and_out_of_order_events_are_counted(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)

    connection.push(ticker(ts=T0_MS + 1000))
    connection.push(ticker(ts=T0_MS + 1000))  # unchanged re-send
    connection.push(ticker(ts=T0_MS))  # older than the last ticker
    connection.push(ticker(ts=T0_MS + 1000, last="56001"))  # same time, new content
    connection.push(trade("t-1", ts=T0_MS + 1000))
    connection.push(trade("t-1", ts=T0_MS + 1000))
    connection.push(trade("t-2", ts=T0_MS))  # earlier execution: published but flagged
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 2)

    assert [str(e.ticker.last_price) for e in h.recorder.of(TickerReceived)] == ["56000", "56001"]
    assert [e.trade.trade_id for e in h.recorder.of(TradeReceived)] == ["t-1", "t-2"]
    diagnostics = h.market().diagnostics
    assert diagnostics.duplicate_events == 2
    assert diagnostics.out_of_order_events == 2
    trades = next(item for item in h.market().channels if item.channel is MarketDataChannel.TRADES)
    assert trades.last_event_at == T0 + timedelta(seconds=1)
    assert trades.last_received_at == T0


async def test_invalid_and_unknown_messages_do_not_break_the_connection(
    cleanup: list[Harness],
) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)

    connection.push("{not json")
    connection.push(trade() | {"price": 56000.5})
    connection.push(trade() | {"price": "-1"})  # parses, but fails domain validation
    connection.push(ticker() | {"data": [{"market": "BTC-EUR", "timestamp": T0_MS}]})
    connection.push({"event": "candle"})
    connection.push(trade(market="DOGE-EUR"))
    connection.push(trade("t-ok"))
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)

    status = h.adapter.status()
    assert status.state is ConnectionState.CONNECTED
    assert status.diagnostics.invalid_messages == 2
    assert status.diagnostics.unknown_messages == 1
    assert status.diagnostics.unexpected_market_messages == 1
    assert h.market().diagnostics.invalid_messages == 2
    assert h.transport.attempts == 1


# -- trade stream coverage ---------------------------------------------------------------


def stream_states(h: Harness) -> list[tuple[TradeStreamState, str | None]]:
    return [(e.state, e.reason) for e in h.recorder.of(TradeStreamStatusChanged)]


async def test_trade_stream_is_live_after_subscription_and_interrupted_on_disconnect(
    cleanup: list[Harness],
) -> None:
    first, second = FakeConnection(), FakeConnection()
    h = Harness(FakeTransport(first, second))
    cleanup.append(h)
    await connect_and_sync(h, first)

    (live,) = h.recorder.of(TradeStreamStatusChanged)
    assert (live.instrument_id, live.source, live.at) == (BTC.id, "bitvavo", T0)
    first.disconnect()
    await eventually(lambda: len(second.sent) == 1)
    second.push(subscribed("BTC-EUR"))
    await eventually(lambda: h.market().subscription is SubscriptionState.SUBSCRIBED)

    assert stream_states(h) == [
        (TradeStreamState.LIVE, "subscribed"),
        (TradeStreamState.INTERRUPTED, "connection_lost"),
        (TradeStreamState.LIVE, "subscribed"),
    ]


async def test_stop_interrupts_the_trade_stream() -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    await connect_and_sync(h, connection)

    await h.adapter.stop()

    assert stream_states(h)[-1] == (TradeStreamState.INTERRUPTED, "connection_lost")


async def test_lost_trade_messages_interrupt_coverage(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)

    connection.push(trade() | {"price": 56000.5})  # unparseable trade
    connection.push(trade() | {"price": "-1"})  # parses, fails domain validation
    connection.push("{not json")  # could have been a trade
    connection.push(ticker() | {"data": [{"market": "BTC-EUR", "timestamp": T0_MS}]})
    connection.push(trade("t-ok"))
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)

    blips = stream_states(h)[1:]
    assert blips == [
        (TradeStreamState.INTERRUPTED, "invalid_trade"),
        (TradeStreamState.LIVE, "invalid_trade"),
        (TradeStreamState.INTERRUPTED, "invalid_trade"),
        (TradeStreamState.LIVE, "invalid_trade"),
        (TradeStreamState.INTERRUPTED, "unreadable_message"),
        (TradeStreamState.LIVE, "unreadable_message"),
    ]  # the invalid ticker does not affect trade coverage


async def test_no_trade_stream_events_without_trades_channel(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), channels=(MarketDataChannel.TICKER,))
    cleanup.append(h)
    await h.adapter.start()
    await eventually(lambda: len(connection.sent_actions("subscribe")) == 1)
    connection.push(subscribed("BTC-EUR", channels=("ticker24h",)))
    await eventually(lambda: h.market().subscription is SubscriptionState.SUBSCRIBED)

    assert h.recorder.of(TradeStreamStatusChanged) == []


# -- order book ---------------------------------------------------------------------------


async def test_order_book_is_published_only_after_snapshot_sync(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)
    connection.push(subscribed("BTC-EUR"))
    await eventually(lambda: len(connection.sent_actions("getBook")) == 1)
    request = connection.sent_actions("getBook")[0]
    assert request == {
        "action": "getBook",
        "requestId": request["requestId"],
        "market": "BTC-EUR",
        "depth": 10,
    }

    connection.push(delta(10, bids=[["97", "1"]]))  # already in the snapshot
    connection.push(delta(11, bids=[["100.5", "4"]]))
    connection.push(trade())
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)
    assert h.recorder.of(OrderBookUpdated) == []
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.MISSING

    connection.push(snapshot(request["requestId"], 10))
    await eventually(lambda: len(h.recorder.of(OrderBookUpdated)) == 1)
    connection.push(delta(12, asks=[["101", "0"]]))
    await eventually(lambda: len(h.recorder.of(OrderBookUpdated)) == 2)

    first, second = h.recorder.of(OrderBookUpdated)
    assert first.sequence == 11
    assert [str(level.price) for level in first.order_book.bids] == ["100.5", "100"]
    assert [str(level.price) for level in second.order_book.asks] == ["102"]
    assert second.sequence == 12
    assert second.order_book.instrument_id == BTC.id
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.CURRENT


async def test_nonce_gap_invalidates_book_and_resynchronizes(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)
    published = len(h.recorder.of(OrderBookUpdated))

    connection.push(delta(13))  # nonce 11 and 12 were missed
    await eventually(lambda: len(connection.sent_actions("getBook")) == 2)

    assert h.market().diagnostics.order_book_resyncs == 1
    assert h.market().order_book is OrderBookSyncState.AWAITING_SNAPSHOT
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.INVALID
    assert len(h.recorder.of(OrderBookUpdated)) == published

    request_id = connection.sent_actions("getBook")[1]["requestId"]
    connection.push(snapshot(request_id, 20))
    await eventually(lambda: h.market().order_book is OrderBookSyncState.SYNCHRONIZED)
    assert h.recorder.of(OrderBookUpdated)[-1].sequence == 20


async def test_nonce_reset_after_engine_restart_resynchronizes(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection, nonce=500)

    connection.push(delta(1))
    await eventually(lambda: len(connection.sent_actions("getBook")) == 2)

    assert h.market().diagnostics.order_book_resyncs == 1


async def test_crossed_book_is_never_published(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    await connect_and_sync(h, connection)
    published = len(h.recorder.of(OrderBookUpdated))

    connection.push(delta(11, bids=[["105", "1"]]))
    await eventually(lambda: len(connection.sent_actions("getBook")) == 2)

    assert len(h.recorder.of(OrderBookUpdated)) == published


async def test_resync_requests_are_rate_limited(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), resync_min_interval=0.3)
    cleanup.append(h)
    await connect_and_sync(h, connection)

    connection.push(delta(30))
    connection.push(trade())
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)
    assert len(connection.sent_actions("getBook")) == 1
    assert h.market().order_book is OrderBookSyncState.UNSYNCHRONIZED

    await eventually(lambda: len(connection.sent_actions("getBook")) == 2)


async def test_snapshot_timeout_and_error_trigger_new_snapshot(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), snapshot_timeout=0.05)
    cleanup.append(h)
    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)
    connection.push(subscribed("BTC-EUR"))

    await eventually(lambda: len(connection.sent_actions("getBook")) == 2)
    second = connection.sent_actions("getBook")[1]["requestId"]
    connection.push({"action": "getBook", "requestId": second, "errorCode": 107, "error": "busy"})
    await eventually(lambda: len(connection.sent_actions("getBook")) == 3)

    assert h.market().diagnostics.order_book_resyncs == 2


async def test_stale_snapshot_response_is_ignored(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    cleanup.append(h)
    request_id = await connect_and_sync(h, connection)
    published = len(h.recorder.of(OrderBookUpdated))

    connection.push(snapshot(request_id, 99))
    connection.push(snapshot(request_id + 100, 99))
    connection.push(trade())
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)

    assert h.adapter.status().diagnostics.stale_snapshot_responses == 2
    assert len(h.recorder.of(OrderBookUpdated)) == published


# -- reconnects, timeouts and shutdown -----------------------------------------------------


async def test_reconnects_with_exponential_backoff(cleanup: list[Harness]) -> None:
    first, second = FakeConnection(), FakeConnection()
    h = Harness(FakeTransport(first, TransportError("refused"), TransportError("refused"), second))
    cleanup.append(h)
    await connect_and_sync(h, first)

    first.disconnect()
    await eventually(lambda: len(second.sent) == 1)

    assert first.closed
    assert h.sleeps == [0.75, 1.5, 3.0]
    assert h.adapter.status().reconnect_count == 3
    assert h.market().subscription is SubscriptionState.PENDING
    assert h.market().order_book is OrderBookSyncState.UNSYNCHRONIZED
    second.push(subscribed("BTC-EUR"))
    await eventually(lambda: h.adapter.state is ConnectionState.CONNECTED)
    assert h.market().subscription is SubscriptionState.SUBSCRIBED


async def test_backoff_is_capped(cleanup: list[Harness]) -> None:
    h = Harness(FakeTransport(*[TransportError("refused")] * 8))
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(h.sleeps) == 8)

    assert h.sleeps == [0.75, 1.5, 3.0, 6.0, 6.0, 6.0, 6.0, 6.0]
    assert all(delay >= 0.5 for delay in h.sleeps)


async def test_backoff_resets_after_stable_connection(cleanup: list[Harness]) -> None:
    connections = [FakeConnection() for _ in range(3)]
    h = Harness(FakeTransport(*connections), stable_after=0)
    cleanup.append(h)

    await h.adapter.start()
    for connection in connections:
        await eventually(lambda c=connection: len(c.sent) == 1)  # type: ignore[misc]
        connection.disconnect()
    await eventually(lambda: len(h.sleeps) == 3)

    assert h.sleeps == [0.75, 0.75, 0.75]


@pytest.mark.parametrize(
    "failure",
    [
        {"event": "error", "errorCode": 105, "error": "rate limited"},
        {"action": "subscribe", "errorCode": 112, "error": "too many messages"},
    ],
)
async def test_rate_limit_error_uses_long_cooldown(
    cleanup: list[Harness], failure: dict[str, Any]
) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), rate_limit_cooldown=900)
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(connection.sent) == 1)
    connection.push(failure)
    await eventually(lambda: len(h.sleeps) == 1)

    assert h.sleeps == [900]
    assert h.adapter.status().last_error == f"rate_limited_{failure['errorCode']}"
    assert connection.closed


async def test_handshake_rate_limit_uses_long_cooldown(cleanup: list[Harness]) -> None:
    h = Harness(
        FakeTransport(TransportRateLimitedError("429")), block_sleep=True, rate_limit_cooldown=900
    )
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(h.sleeps) == 1)

    assert h.sleeps == [900]
    assert h.adapter.status().last_error == "handshake_rate_limited"
    assert h.adapter.status().next_reconnect_at == T0 + timedelta(seconds=900)


async def test_subscription_timeout_reconnects(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), subscription_timeout=0.05)
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(h.sleeps) == 1)

    assert h.adapter.status().last_error == "subscription_timeout"
    assert connection.closed


async def test_idle_connection_reconnects(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), idle_timeout=0.1)
    cleanup.append(h)
    await connect_and_sync(h, connection)

    await eventually(lambda: len(h.sleeps) == 1)

    assert h.adapter.status().last_error == "idle_timeout"


async def test_connect_timeout_reconnects(cleanup: list[Harness]) -> None:
    h = Harness(FakeTransport(), connect_timeout=0.05)
    cleanup.append(h)

    await h.adapter.start()
    await eventually(lambda: len(h.sleeps) == 1)

    assert h.adapter.status().last_error == "connect_timeout"
    assert h.transport.connect_cancelled


async def test_stop_during_connection_attempt_cancels_cleanly() -> None:
    h = Harness(FakeTransport())

    await h.adapter.start()
    await eventually(lambda: h.transport.attempts == 1)
    await asyncio.wait_for(h.adapter.stop(), 1)

    assert h.transport.connect_cancelled
    assert h.adapter.state is ConnectionState.STOPPED


async def test_stop_closes_open_connection() -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection))
    await connect_and_sync(h, connection)

    await asyncio.wait_for(h.adapter.stop(), 1)

    assert connection.closed
    assert h.adapter.state is ConnectionState.STOPPED
    await h.adapter.stop()  # idempotent


async def test_adapter_restarts_with_one_subscription_and_no_leaked_task() -> None:
    first, second = FakeConnection(), FakeConnection()
    h = Harness(FakeTransport(first, second))

    await connect_and_sync(h, first)
    await h.adapter.stop()
    assert first.closed
    assert h.adapter._task is None

    await connect_and_sync(h, second)
    assert len(second.sent_actions("subscribe")) == 1
    assert h.adapter.state is ConnectionState.CONNECTED
    await h.adapter.stop()
    assert second.closed
    assert h.adapter._task is None


async def test_stop_during_backoff_sleep() -> None:
    h = Harness(FakeTransport(TransportError("refused")), block_sleep=True)

    await h.adapter.start()
    await eventually(lambda: h.adapter.state is ConnectionState.RECONNECTING)
    await asyncio.wait_for(h.adapter.stop(), 1)

    assert h.adapter.state is ConnectionState.STOPPED


# -- data quality -----------------------------------------------------------------------


async def test_data_quality_transitions(cleanup: list[Harness]) -> None:
    connection = FakeConnection()
    h = Harness(FakeTransport(connection), block_sleep=True, stale_after=15, trades_stale_after=300)
    cleanup.append(h)
    assert h.quality(MarketDataChannel.TICKER) is DataQualityStatus.MISSING

    await connect_and_sync(h, connection)
    connection.push(ticker())
    connection.push(trade())
    await eventually(lambda: len(h.recorder.of(TradeReceived)) == 1)
    assert h.quality(MarketDataChannel.TICKER) is DataQualityStatus.CURRENT
    assert h.quality(MarketDataChannel.TRADES) is DataQualityStatus.CURRENT
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.CURRENT

    h.clock.now = T0 + timedelta(seconds=16)
    assert h.quality(MarketDataChannel.TICKER) is DataQualityStatus.STALE
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.STALE
    assert h.quality(MarketDataChannel.TRADES) is DataQualityStatus.CURRENT

    connection.push(ticker(ts=T0_MS + 16_000))
    await eventually(lambda: len(h.recorder.of(TickerReceived)) == 2)
    assert h.quality(MarketDataChannel.TICKER) is DataQualityStatus.CURRENT

    connection.disconnect()
    await eventually(lambda: h.adapter.state is ConnectionState.RECONNECTING)
    assert h.quality(MarketDataChannel.TICKER) is DataQualityStatus.STALE
    assert h.quality(MarketDataChannel.TRADES) is DataQualityStatus.STALE
    assert h.quality(MarketDataChannel.ORDER_BOOK) is DataQualityStatus.STALE


async def test_status_before_start_reports_stopped() -> None:
    h = Harness(FakeTransport())

    status = h.adapter.status()

    assert status.state is ConnectionState.STOPPED
    assert status.source == "bitvavo"
    assert status.reconnect_count == 0
    assert h.market().subscription is SubscriptionState.PENDING


async def test_configuration_requires_markets_and_channels() -> None:
    with pytest.raises(ValueError):
        Harness(FakeTransport(), markets=())
    with pytest.raises(ValueError):
        Harness(FakeTransport(), channels=frozenset())
