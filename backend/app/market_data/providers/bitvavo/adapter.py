"""Bitvavo public WebSocket market-data adapter (ticker24h, trades, book).

Only public channels are used, so no credentials exist anywhere in this
adapter. It normalizes messages into domain models and publishes them as
generic events; it never computes indicators, signals or orders.
"""

import asyncio
import json
import logging
import random
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from pydantic import ValidationError

from app.core.config import Settings
from app.domain.market import (
    DataQuality,
    DataQualityStatus,
    Instrument,
    InstrumentId,
    assess_freshness,
)
from app.market_data.backoff import BackoffPolicy, ExponentialBackoff
from app.market_data.bus import MarketDataPublisher
from app.market_data.channels import MarketDataChannel
from app.market_data.events import (
    OrderBookUpdated,
    TickerReceived,
    TradeReceived,
    TradeStreamState,
    TradeStreamStatusChanged,
)
from app.market_data.instrument_resolver import InstrumentResolver
from app.market_data.providers.bitvavo.mapping import (
    SOURCE,
    IncompleteTickerError,
    to_order_book,
    to_ticker,
    to_trade,
)
from app.market_data.providers.bitvavo.messages import (
    BitvavoMessageError,
    BookSnapshotMessage,
    BookUpdateMessage,
    ErrorMessage,
    SubscribedMessage,
    Ticker24hData,
    Ticker24hMessage,
    TradeMessage,
    UnknownMessage,
    parse_message,
)
from app.market_data.providers.bitvavo.order_book import (
    BookOutcome,
    BookResult,
    OrderBookSynchronizer,
)
from app.market_data.status import (
    ChannelStatus,
    ConnectionState,
    MarketDiagnostics,
    MarketStatus,
    OrderBookSyncState,
    ProviderDiagnostics,
    ProviderStatus,
    SubscriptionState,
)
from app.market_data.transport import (
    TransportClosedError,
    TransportError,
    TransportRateLimitedError,
    WebSocketConnection,
    WebSocketTransport,
)

logger = logging.getLogger(__name__)

_CHANNEL_NAMES: dict[MarketDataChannel, str] = {
    MarketDataChannel.TICKER: "ticker24h",
    MarketDataChannel.TRADES: "trades",
    MarketDataChannel.ORDER_BOOK: "book",
}
# 105: IP/account rate-limit ban; 112: more than 5000 WebSocket messages per second.
_RATE_LIMIT_ERROR_CODES = frozenset({105, 112})
_TRADE_ID_CACHE_SIZE = 4096
_CLOSE_TIMEOUT_SECONDS = 5


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _validation_fields(exc: ValidationError) -> str:
    return ", ".join(sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()}))[:200]


@dataclass(frozen=True, slots=True)
class BitvavoAdapterConfig:
    markets: tuple[str, ...]
    channels: frozenset[MarketDataChannel] = frozenset(MarketDataChannel)
    url: str = "wss://ws.bitvavo.com/v2/"
    connect_timeout: float = 10
    subscription_timeout: float = 10
    idle_timeout: float = 60  # 0 disables the idle watchdog
    backoff: BackoffPolicy = BackoffPolicy()
    stable_after: float = 60
    rate_limit_cooldown: float = 900
    order_book_depth: int = 25
    snapshot_depth: int = 1000
    snapshot_timeout: float = 10
    resync_min_interval: float = 5
    stale_after: float = 15
    trades_stale_after: float = 300

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            markets=settings.bitvavo_markets,
            channels=frozenset(MarketDataChannel(c) for c in settings.bitvavo_channels),
            url=settings.bitvavo_ws_url,
            connect_timeout=settings.bitvavo_connect_timeout_seconds,
            subscription_timeout=settings.bitvavo_subscription_timeout_seconds,
            idle_timeout=settings.bitvavo_idle_timeout_seconds,
            backoff=BackoffPolicy(
                initial_delay=settings.bitvavo_reconnect_initial_delay_seconds,
                max_delay=settings.bitvavo_reconnect_max_delay_seconds,
                multiplier=settings.bitvavo_reconnect_multiplier,
            ),
            stable_after=settings.bitvavo_reconnect_stable_after_seconds,
            rate_limit_cooldown=settings.bitvavo_rate_limit_cooldown_seconds,
            order_book_depth=settings.bitvavo_order_book_depth,
            snapshot_depth=settings.bitvavo_order_book_snapshot_depth,
            snapshot_timeout=settings.bitvavo_order_book_snapshot_timeout_seconds,
            resync_min_interval=settings.bitvavo_order_book_resync_min_interval_seconds,
            stale_after=settings.bitvavo_stale_after_seconds,
            trades_stale_after=settings.bitvavo_trades_stale_after_seconds,
        )


class _ReconnectRequiredError(Exception):
    def __init__(self, reason: str, *, rate_limited: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rate_limited = rate_limited


@dataclass(slots=True)
class _MarketState:
    external_id: str
    book: OrderBookSynchronizer | None
    instrument: Instrument | None = None
    subscription: SubscriptionState = SubscriptionState.PENDING
    last_event_at: dict[MarketDataChannel, datetime] = field(default_factory=dict)
    last_received_at: dict[MarketDataChannel, datetime] = field(default_factory=dict)
    invalid_messages: int = 0
    duplicate_events: int = 0
    out_of_order_events: int = 0
    order_book_resyncs: int = 0
    last_ticker: Ticker24hData | None = None
    last_trade_at: datetime | None = None
    trade_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    snapshot_request_id: int | None = None
    snapshot_deadline: float | None = None
    resync_at: float | None = None
    resync_not_before: float = float("-inf")

    @property
    def instrument_id(self) -> InstrumentId:
        assert self.instrument is not None
        return self.instrument.id


class BitvavoMarketDataAdapter:
    def __init__(
        self,
        config: BitvavoAdapterConfig,
        *,
        transport: WebSocketTransport,
        resolver: InstrumentResolver,
        publisher: MarketDataPublisher,
        clock: Callable[[], datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        random_fn: Callable[[], float] = random.random,
    ) -> None:
        if not config.markets:
            raise ValueError("at least one market must be configured")
        if not config.channels:
            raise ValueError("at least one channel must be enabled")
        self._config = config
        self._transport = transport
        self._resolver = resolver
        self._publisher = publisher
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._random = random_fn
        self._channel_names = [n for c, n in _CHANNEL_NAMES.items() if c in config.channels]
        self._trades_enabled = MarketDataChannel.TRADES in config.channels
        self._markets = {
            market: _MarketState(
                market,
                book=OrderBookSynchronizer(
                    publish_depth=config.order_book_depth, snapshot_depth=config.snapshot_depth
                )
                if MarketDataChannel.ORDER_BOOK in config.channels
                else None,
            )
            for market in config.markets
        }
        self._task: asyncio.Task[None] | None = None
        self._state = ConnectionState.STOPPED
        self._connection_open = False
        self._connected_since: datetime | None = None
        self._connected_mono: float | None = None
        self._last_message_at: datetime | None = None
        self._last_message_mono = 0.0
        self._last_subscription_at: datetime | None = None
        self._next_reconnect_at: datetime | None = None
        self._reconnect_count = 0
        self._last_error: str | None = None
        self._pending: deque[str] = deque()
        self._pending_market: str | None = None
        self._pending_deadline: float | None = None
        self._request_id = 0
        self._warned_markets: set[str] = set()
        self._invalid_messages = 0
        self._unknown_messages = 0
        self._unexpected_market_messages = 0
        self._stale_snapshot_responses = 0
        self._provider_errors = 0

    @property
    def source(self) -> str:
        return SOURCE

    @property
    def state(self) -> ConnectionState:
        return self._state

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        logger.info(
            "Starting Bitvavo market-data adapter",
            extra={
                "event": "market_data.provider_starting",
                "provider": SOURCE,
                "count": len(self._markets),
            },
        )
        self._task = asyncio.create_task(self._run(), name="bitvavo-market-data")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        logger.info(
            "Bitvavo market-data adapter stopped",
            extra={"event": "market_data.provider_stopped", "provider": SOURCE},
        )

    # -- connection supervisor -------------------------------------------------

    async def _run(self) -> None:
        backoff = ExponentialBackoff(self._config.backoff, self._random)
        try:
            while True:
                rate_limited = False
                try:
                    await self._run_connection()
                    reason = "connection_ended"
                except _ReconnectRequiredError as exc:
                    reason, rate_limited = exc.reason, exc.rate_limited
                except TransportRateLimitedError:
                    reason, rate_limited = "handshake_rate_limited", True
                except TransportClosedError:
                    reason = "connection_closed"
                except TransportError as exc:
                    reason = f"transport_error: {exc}"[:120]
                except Exception as exc:
                    reason = type(exc).__name__
                    logger.error(
                        "Unexpected Bitvavo adapter failure",
                        exc_info=True,
                        extra={
                            "event": "market_data.provider_failure",
                            "provider": SOURCE,
                            "error_type": reason,
                        },
                    )

                if (
                    self._connected_mono is not None
                    and self._monotonic() - self._connected_mono >= self._config.stable_after
                ):
                    backoff.reset()
                self._connected_since = None
                self._connected_mono = None
                delay = self._config.rate_limit_cooldown if rate_limited else backoff.next_delay()
                self._reconnect_count += 1
                self._last_error = reason
                self._state = ConnectionState.RECONNECTING
                self._next_reconnect_at = self._clock() + timedelta(seconds=delay)
                logger.warning(
                    "Bitvavo connection unavailable; reconnect scheduled",
                    extra={
                        "event": "market_data.reconnect_scheduled",
                        "provider": SOURCE,
                        "reason": reason,
                        "attempt": self._reconnect_count,
                        "delay_seconds": round(delay, 3),
                    },
                )
                await self._sleep(delay)
                self._next_reconnect_at = None
        finally:
            self._state = ConnectionState.STOPPED
            self._next_reconnect_at = None
            self._connected_since = None
            self._connected_mono = None

    async def _run_connection(self) -> None:
        self._state = ConnectionState.CONNECTING
        targets = await self._resolve_markets()
        if not targets:
            raise _ReconnectRequiredError("no_mapped_markets")
        logger.info(
            "Connecting to Bitvavo WebSocket",
            extra={"event": "market_data.connecting", "provider": SOURCE},
        )
        try:
            connection = await asyncio.wait_for(
                self._transport.connect(self._config.url), self._config.connect_timeout
            )
        except TimeoutError:
            raise _ReconnectRequiredError("connect_timeout") from None
        self._connection_open = True
        self._connected_since = self._clock()
        self._connected_mono = self._last_message_mono = self._monotonic()
        try:
            self._state = ConnectionState.SUBSCRIBING
            self._pending = deque(targets)
            await self._subscribe_next(connection)
            await self._receive_loop(connection)
        finally:
            self._on_disconnect()
            with suppress(Exception):
                await asyncio.wait_for(connection.close(), _CLOSE_TIMEOUT_SECONDS)

    async def _resolve_markets(self) -> list[str]:
        try:
            resolved = await self._resolver.resolve(SOURCE, tuple(self._markets))
        except Exception as exc:
            logger.warning(
                "Could not resolve Bitvavo instrument mappings",
                extra={
                    "event": "market_data.resolution_failed",
                    "provider": SOURCE,
                    "error_type": type(exc).__name__,
                },
            )
            raise _ReconnectRequiredError("instrument_resolution_failed") from None
        targets: list[str] = []
        for market, state in self._markets.items():
            instrument = resolved.instruments.get(market)
            state.instrument = instrument
            if instrument is None:
                state.subscription = SubscriptionState.UNKNOWN_MARKET
            elif not instrument.is_active:
                state.subscription = SubscriptionState.INACTIVE_INSTRUMENT
                logger.warning(
                    "Mapped instrument is inactive; market will not be subscribed",
                    extra={
                        "event": "market_data.inactive_instrument",
                        "provider": SOURCE,
                        "market": market,
                    },
                )
            else:
                state.subscription = SubscriptionState.PENDING
                targets.append(market)
        return targets

    def _on_disconnect(self) -> None:
        self._connection_open = False
        self._pending.clear()
        self._pending_market = None
        self._pending_deadline = None
        for state in self._markets.values():
            if state.book is not None:
                state.book.reset()
            state.snapshot_request_id = None
            state.snapshot_deadline = None
            state.resync_at = None
            if state.subscription is SubscriptionState.SUBSCRIBED:
                state.subscription = SubscriptionState.PENDING
                self._publish_trade_stream(state, TradeStreamState.INTERRUPTED, "connection_lost")

    def _publish_trade_stream(
        self,
        state: _MarketState,
        stream_state: TradeStreamState,
        reason: str,
        at: datetime | None = None,
    ) -> None:
        if not self._trades_enabled or state.instrument is None:
            return
        self._publisher.publish(
            TradeStreamStatusChanged(
                instrument_id=state.instrument.id,
                source=SOURCE,
                state=stream_state,
                at=self._clock() if at is None else at,
                reason=reason,
            )
        )

    def _trade_data_lost(self, states: list[_MarketState], reason: str) -> None:
        """Tell consumers that a trade message was lost; the stream itself continues."""
        now = self._clock()
        for state in states:
            if state.subscription is SubscriptionState.SUBSCRIBED:
                self._publish_trade_stream(state, TradeStreamState.INTERRUPTED, reason, now)
                self._publish_trade_stream(state, TradeStreamState.LIVE, reason, now)

    # -- subscriptions -----------------------------------------------------------

    async def _send(self, connection: WebSocketConnection, payload: dict[str, Any]) -> None:
        await connection.send(json.dumps(payload, separators=(",", ":")))

    async def _subscribe_next(self, connection: WebSocketConnection) -> None:
        """Subscribe one market at a time so a rejection is attributable to one market."""
        if self._pending:
            market = self._pending.popleft()
            self._pending_market = market
            self._pending_deadline = self._monotonic() + self._config.subscription_timeout
            await self._send(
                connection,
                {
                    "action": "subscribe",
                    "channels": [
                        {"name": name, "markets": [market]} for name in self._channel_names
                    ],
                },
            )
            return
        self._pending_market = None
        self._pending_deadline = None
        subscribed = sum(
            s.subscription is SubscriptionState.SUBSCRIBED for s in self._markets.values()
        )
        if not subscribed:
            raise _ReconnectRequiredError("no_subscriptions_accepted")
        self._state = ConnectionState.CONNECTED
        logger.info(
            "Bitvavo market data connected",
            extra={"event": "market_data.connected", "provider": SOURCE, "count": subscribed},
        )

    async def _on_subscribed(
        self, connection: WebSocketConnection, message: SubscribedMessage
    ) -> None:
        market = self._pending_market
        if market is None:
            logger.debug(
                "Unsolicited subscription confirmation",
                extra={"event": "market_data.unsolicited_confirmation", "provider": SOURCE},
            )
            return
        state = self._markets[market]
        if all(market in message.subscriptions.get(name, ()) for name in self._channel_names):
            state.subscription = SubscriptionState.SUBSCRIBED
            self._last_subscription_at = self._clock()
            logger.info(
                "Subscribed to Bitvavo market",
                extra={"event": "market_data.subscribed", "provider": SOURCE, "market": market},
            )
            self._publish_trade_stream(state, TradeStreamState.LIVE, "subscribed")
            if state.book is not None:
                state.resync_at = max(self._monotonic(), state.resync_not_before)
        else:
            state.subscription = SubscriptionState.REJECTED
            logger.warning(
                "Bitvavo did not confirm all requested channels",
                extra={
                    "event": "market_data.subscription_incomplete",
                    "provider": SOURCE,
                    "market": market,
                },
            )
        await self._subscribe_next(connection)

    # -- receive loop and timers ---------------------------------------------------

    async def _receive_loop(self, connection: WebSocketConnection) -> None:
        while True:
            timeout = self._next_timeout()
            try:
                text = await asyncio.wait_for(connection.receive(), timeout)
            except TimeoutError:
                await self._on_timers(connection)
                continue
            self._last_message_mono = self._monotonic()
            self._last_message_at = received_at = self._clock()
            await self._handle(connection, text, received_at)
            # Timers are also checked under constant traffic, which never times out.
            await self._on_timers(connection)

    def _next_timeout(self) -> float | None:
        deadlines: list[float] = []
        if self._config.idle_timeout > 0:
            deadlines.append(self._last_message_mono + self._config.idle_timeout)
        if self._pending_deadline is not None:
            deadlines.append(self._pending_deadline)
        for state in self._markets.values():
            if state.snapshot_deadline is not None:
                deadlines.append(state.snapshot_deadline)
            if state.resync_at is not None:
                deadlines.append(state.resync_at)
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - self._monotonic())

    async def _on_timers(self, connection: WebSocketConnection) -> None:
        now = self._monotonic()
        if (
            self._config.idle_timeout > 0
            and now - self._last_message_mono >= self._config.idle_timeout
        ):
            raise _ReconnectRequiredError("idle_timeout")
        if self._pending_deadline is not None and now >= self._pending_deadline:
            raise _ReconnectRequiredError("subscription_timeout")
        for state in self._markets.values():
            if state.snapshot_deadline is not None and now >= state.snapshot_deadline:
                self._schedule_resync(state, "snapshot timeout")
            if state.resync_at is not None and now >= state.resync_at:
                await self._request_snapshot(connection, state)

    def _schedule_resync(
        self, state: _MarketState, reason: str, result: BookResult | None = None
    ) -> None:
        assert state.book is not None
        state.book.reset()
        state.order_book_resyncs += 1
        state.snapshot_request_id = None
        state.snapshot_deadline = None
        state.resync_at = max(self._monotonic(), state.resync_not_before)
        logger.warning(
            "Order book invalidated; resynchronizing from a new snapshot",
            extra={
                "event": "market_data.order_book_resync",
                "provider": SOURCE,
                "market": state.external_id,
                "reason": reason,
                "nonce": None if result is None else result.nonce,
                "expected_nonce": None if result is None else result.expected_nonce,
                "count": state.order_book_resyncs,
            },
        )

    async def _request_snapshot(self, connection: WebSocketConnection, state: _MarketState) -> None:
        assert state.book is not None
        self._request_id += 1
        now = self._monotonic()
        state.resync_at = None
        state.snapshot_request_id = self._request_id
        state.snapshot_deadline = now + self._config.snapshot_timeout
        state.resync_not_before = now + self._config.resync_min_interval
        # Buffering starts before the request, so every delta newer than the
        # snapshot is retained and can be replayed on top of it.
        state.book.begin_sync()
        await self._send(
            connection,
            {
                "action": "getBook",
                "requestId": self._request_id,
                "market": state.external_id,
                "depth": self._config.snapshot_depth,
            },
        )

    # -- message handling ------------------------------------------------------------

    async def _handle(
        self, connection: WebSocketConnection, text: str, received_at: datetime
    ) -> None:
        try:
            message = parse_message(text)
        except BitvavoMessageError as exc:
            self._invalid_messages += 1
            logger.warning(
                "Discarded invalid Bitvavo message",
                extra={
                    "event": "market_data.invalid_message",
                    "provider": SOURCE,
                    "reason": exc.reason,
                    "count": self._invalid_messages,
                },
            )
            if exc.event is None:
                # Unreadable message: it may have been a trade for any market.
                self._trade_data_lost(list(self._markets.values()), "unreadable_message")
            elif exc.event == "trade":
                known = self._markets.get(exc.market or "")
                lost = [known] if known is not None else list(self._markets.values())
                self._trade_data_lost(lost, "invalid_trade")
            return
        match message:
            case Ticker24hMessage():
                for data in message.data:
                    self._on_ticker(data, received_at)
            case TradeMessage():
                self._on_trade(message, received_at)
            case BookUpdateMessage():
                self._on_book_update(message, received_at)
            case BookSnapshotMessage():
                self._on_snapshot(message, received_at)
            case SubscribedMessage():
                await self._on_subscribed(connection, message)
            case ErrorMessage():
                await self._on_error(connection, message)
            case UnknownMessage():
                self._unknown_messages += 1
                logger.debug(
                    "Ignored unknown Bitvavo message",
                    extra={
                        "event": "market_data.unknown_message",
                        "provider": SOURCE,
                        "reason": message.kind,
                    },
                )

    def _data_market(self, market: str) -> _MarketState | None:
        state = self._markets.get(market)
        if (
            state is not None
            and state.instrument is not None
            and (
                state.subscription is SubscriptionState.SUBSCRIBED or market == self._pending_market
            )
        ):
            return state
        self._unexpected_market_messages += 1
        if market not in self._warned_markets and len(self._warned_markets) < 100:
            self._warned_markets.add(market)
            logger.warning(
                "Received data for a market that is not subscribed",
                extra={
                    "event": "market_data.unexpected_market",
                    "provider": SOURCE,
                    "market": market[:32],
                },
            )
        return None

    def _invalid(self, state: _MarketState, channel: MarketDataChannel, reason: str) -> None:
        state.invalid_messages += 1
        logger.warning(
            "Discarded invalid market data",
            extra={
                "event": "market_data.invalid_data",
                "provider": SOURCE,
                "market": state.external_id,
                "channel": channel.value,
                "reason": reason,
            },
        )

    def _on_ticker(self, data: Ticker24hData, received_at: datetime) -> None:
        state = self._data_market(data.market)
        if state is None:
            return
        channel = MarketDataChannel.TICKER
        previous = state.last_ticker
        if previous is not None and data.timestamp <= previous.timestamp:
            if data == previous:
                # Bitvavo re-sends the unchanged ticker; the feed is alive but has no news.
                state.duplicate_events += 1
                state.last_received_at[channel] = received_at
                logger.debug(
                    "Duplicate ticker ignored",
                    extra={"event": "market_data.duplicate", "market": state.external_id},
                )
                return
            if data.timestamp < previous.timestamp:
                state.out_of_order_events += 1
                logger.warning(
                    "Out-of-order ticker ignored",
                    extra={
                        "event": "market_data.out_of_order",
                        "provider": SOURCE,
                        "market": state.external_id,
                        "channel": channel.value,
                    },
                )
                return
        try:
            ticker = to_ticker(data, state.instrument_id)
        except IncompleteTickerError as exc:
            self._invalid(state, channel, str(exc))
            return
        except ValidationError as exc:
            self._invalid(state, channel, _validation_fields(exc))
            return
        state.last_ticker = data
        state.last_event_at[channel] = ticker.timestamp
        state.last_received_at[channel] = received_at
        self._publisher.publish(TickerReceived(ticker=ticker, received_at=received_at))

    def _on_trade(self, message: TradeMessage, received_at: datetime) -> None:
        state = self._data_market(message.market)
        if state is None:
            return
        channel = MarketDataChannel.TRADES
        if message.id in state.trade_ids:
            state.trade_ids.move_to_end(message.id)
            state.duplicate_events += 1
            logger.info(
                "Duplicate trade ignored",
                extra={
                    "event": "market_data.duplicate",
                    "provider": SOURCE,
                    "market": state.external_id,
                    "channel": channel.value,
                },
            )
            return
        try:
            trade = to_trade(message, state.instrument_id)
        except ValidationError as exc:
            self._invalid(state, channel, _validation_fields(exc))
            self._trade_data_lost([state], "invalid_trade")
            return
        state.trade_ids[message.id] = None
        if len(state.trade_ids) > _TRADE_ID_CACHE_SIZE:
            state.trade_ids.popitem(last=False)
        if state.last_trade_at is not None and trade.timestamp < state.last_trade_at:
            # Still a real execution: publish it, but make the ordering anomaly visible.
            state.out_of_order_events += 1
            logger.warning(
                "Out-of-order trade timestamp",
                extra={
                    "event": "market_data.out_of_order",
                    "provider": SOURCE,
                    "market": state.external_id,
                    "channel": channel.value,
                },
            )
        else:
            state.last_trade_at = trade.timestamp
            state.last_event_at[channel] = trade.timestamp
        state.last_received_at[channel] = received_at
        self._publisher.publish(TradeReceived(trade=trade, received_at=received_at))

    def _on_book_update(self, message: BookUpdateMessage, received_at: datetime) -> None:
        state = self._data_market(message.market)
        if state is None or state.book is None:
            return
        result = state.book.apply_delta(
            message.nonce, message.timestamp, message.bids, message.asks
        )
        if result.outcome is BookOutcome.RESYNC_REQUIRED:
            self._schedule_resync(state, result.reason or "invalid delta", result)
        elif result.outcome is BookOutcome.APPLIED:
            self._publish_book(state, received_at)

    def _on_snapshot(self, message: BookSnapshotMessage, received_at: datetime) -> None:
        snapshot = message.response
        state = next(
            (s for s in self._markets.values() if s.snapshot_request_id == message.requestId),
            None,
        )
        if state is None or state.book is None or state.external_id != snapshot.market:
            self._stale_snapshot_responses += 1
            logger.info(
                "Ignored order book snapshot that is no longer requested",
                extra={
                    "event": "market_data.stale_snapshot",
                    "provider": SOURCE,
                    "ws_request_id": message.requestId,
                },
            )
            return
        state.snapshot_request_id = None
        state.snapshot_deadline = None
        result = state.book.apply_snapshot(
            snapshot.nonce, snapshot.timestamp, snapshot.bids, snapshot.asks
        )
        if result.outcome is BookOutcome.APPLIED:
            logger.info(
                "Order book synchronized",
                extra={
                    "event": "market_data.order_book_synchronized",
                    "provider": SOURCE,
                    "market": state.external_id,
                    "nonce": result.nonce,
                },
            )
            self._publish_book(state, received_at)
        else:
            self._schedule_resync(state, result.reason or "invalid snapshot", result)

    def _publish_book(self, state: _MarketState, received_at: datetime) -> None:
        assert state.book is not None
        view = state.book.view()
        if view is None:
            self._schedule_resync(state, "known depth fell below publish depth")
            return
        try:
            order_book = to_order_book(view, state.instrument_id)
        except ValidationError as exc:
            self._schedule_resync(state, "domain validation failed: " + _validation_fields(exc))
            return
        state.last_event_at[MarketDataChannel.ORDER_BOOK] = order_book.timestamp
        state.last_received_at[MarketDataChannel.ORDER_BOOK] = received_at
        self._publisher.publish(
            OrderBookUpdated(order_book=order_book, received_at=received_at, sequence=view.nonce)
        )

    async def _on_error(self, connection: WebSocketConnection, message: ErrorMessage) -> None:
        self._provider_errors += 1
        extra = {
            "event": "market_data.provider_error",
            "provider": SOURCE,
            "error_code": message.code,
            "reason": message.text,
            "market": message.market,
        }
        if message.code in _RATE_LIMIT_ERROR_CODES:
            logger.error("Bitvavo rate limit reached", extra=extra)
            raise _ReconnectRequiredError(f"rate_limited_{message.code}", rate_limited=True)
        if message.action == "subscribe" and self._pending_market is not None:
            self._markets[self._pending_market].subscription = SubscriptionState.REJECTED
            logger.warning(
                "Bitvavo rejected a market subscription",
                extra={**extra, "market": self._pending_market},
            )
            await self._subscribe_next(connection)
            return
        if message.action == "getBook":
            state = next(
                (
                    s
                    for s in self._markets.values()
                    if s.snapshot_request_id is not None
                    and s.snapshot_request_id == message.request_id
                ),
                None,
            )
            if state is not None:
                self._schedule_resync(state, f"snapshot request failed ({message.code})")
                return
        logger.warning("Bitvavo returned an error", extra=extra)

    # -- status ----------------------------------------------------------------------

    def status(self) -> ProviderStatus:
        now = self._clock()
        return ProviderStatus(
            source=SOURCE,
            state=self._state,
            connected_since=self._connected_since,
            last_message_at=self._last_message_at,
            last_subscription_at=self._last_subscription_at,
            reconnect_count=self._reconnect_count,
            last_error=self._last_error,
            next_reconnect_at=self._next_reconnect_at,
            markets=tuple(self._market_status(state, now) for state in self._markets.values()),
            diagnostics=ProviderDiagnostics(
                invalid_messages=self._invalid_messages,
                unknown_messages=self._unknown_messages,
                unexpected_market_messages=self._unexpected_market_messages,
                stale_snapshot_responses=self._stale_snapshot_responses,
                provider_errors=self._provider_errors,
            ),
        )

    def _market_status(self, state: _MarketState, now: datetime) -> MarketStatus:
        live = self._connection_open and state.subscription is SubscriptionState.SUBSCRIBED
        channels: list[ChannelStatus] = []
        for channel in _CHANNEL_NAMES:
            if channel not in self._config.channels:
                continue
            received = state.last_received_at.get(channel)
            channels.append(
                ChannelStatus(
                    channel=channel,
                    last_event_at=state.last_event_at.get(channel),
                    last_received_at=received,
                    quality=self._quality(state, channel, received, now, live),
                )
            )
        return MarketStatus(
            external_id=state.external_id,
            instrument_id=None if state.instrument is None else state.instrument.id,
            subscription=state.subscription,
            order_book=None if state.book is None else state.book.state,
            channels=tuple(channels),
            diagnostics=MarketDiagnostics(
                invalid_messages=state.invalid_messages,
                duplicate_events=state.duplicate_events,
                out_of_order_events=state.out_of_order_events,
                order_book_resyncs=state.order_book_resyncs,
            ),
        )

    def _quality(
        self,
        state: _MarketState,
        channel: MarketDataChannel,
        received: datetime | None,
        now: datetime,
        live: bool,
    ) -> DataQuality:
        if received is None:
            return DataQuality(status=DataQualityStatus.MISSING, reason="No data received")
        if not live:
            return DataQuality(
                status=DataQualityStatus.STALE, reason="Market is not currently subscribed"
            )
        if channel is MarketDataChannel.ORDER_BOOK and (
            state.book is None or state.book.state is not OrderBookSyncState.SYNCHRONIZED
        ):
            return DataQuality(
                status=DataQualityStatus.INVALID, reason="Order book is resynchronizing"
            )
        max_age = (
            self._config.trades_stale_after
            if channel is MarketDataChannel.TRADES
            else self._config.stale_after
        )
        return assess_freshness(received, now=now, max_age=timedelta(seconds=max_age))
