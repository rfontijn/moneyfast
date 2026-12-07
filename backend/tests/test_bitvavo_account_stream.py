"""Private account-stream protocol tests; fake transport or localhost only."""

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from websockets.asyncio.server import ServerConnection, serve

import app.live_trading.bitvavo.account_stream as account_stream_module
from app.live_trading.bitvavo.account_stream import (
    AccountStreamCategory,
    AccountStreamError,
    BitvavoAccountStream,
)
from app.live_trading.reconciliation_trigger import ReconciliationTriggerReason
from app.market_data.transport import (
    TransportClosedError,
    TransportError,
    TransportRateLimitedError,
    WebSocketConnection,
    WebsocketsTransport,
    WebSocketTransport,
)

KEY = "unit-account-key"
SECRET = "unit-account-secret"
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
MARKETS = ("BTC-EUR", "ETH-EUR")


class FakeConnection:
    def __init__(self) -> None:
        self.sent: asyncio.Queue[str] = asyncio.Queue()
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.closed = False

    async def send(self, message: str) -> None:
        await self.sent.put(message)

    async def receive(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(TransportClosedError("connection closed"))

    def frame(self, payload: object) -> None:
        self.incoming.put_nowait(json.dumps(payload))


class FakeTransport:
    def __init__(self, *connections: FakeConnection | Exception) -> None:
        self.connections = list(connections)
        self.urls: list[str] = []

    async def connect(self, url: str) -> WebSocketConnection:
        self.urls.append(url)
        if not self.connections:
            raise TransportError("no fake connection available")
        connection = self.connections.pop(0)
        if isinstance(connection, Exception):
            raise connection
        return connection


class FakeRequester:
    def __init__(self) -> None:
        self.reasons: asyncio.Queue[ReconciliationTriggerReason] = asyncio.Queue()

    def request(self, reason: ReconciliationTriggerReason) -> None:
        self.reasons.put_nowait(reason)


class HeldSleep:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, _: float) -> None:
        self.started.set()
        await self.release.wait()


def stream(
    transport: WebSocketTransport,
    requester: FakeRequester,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    markets: tuple[str, ...] = MARKETS,
    handshake_timeout: float = 10,
) -> BitvavoAccountStream:
    return BitvavoAccountStream(
        api_key=SecretStr(KEY),
        api_secret=SecretStr(SECRET),
        markets=markets,
        requester=requester,
        clock=lambda: NOW,
        sleep=sleep,
        handshake_timeout=handshake_timeout,
        reconnect_backoff=0.1,
        max_reconnect_backoff=0.2,
        websocket_rate_limit_cooldown=0.3,
        transport=transport,
    )


async def receive_json(connection: FakeConnection) -> dict[str, object]:
    frame = json.loads(await asyncio.wait_for(connection.sent.get(), timeout=1))
    assert isinstance(frame, dict)
    return frame


async def acknowledge(connection: FakeConnection, *, markets: tuple[str, ...] = MARKETS) -> None:
    await receive_json(connection)
    connection.frame({"event": "authenticate", "authenticated": True})
    subscribe = await receive_json(connection)
    assert subscribe == {
        "action": "subscribe",
        "channels": [{"name": "account", "markets": list(MARKETS)}],
    }
    connection.frame({"event": "subscribed", "subscriptions": {"account": list(markets)}})


@pytest.mark.asyncio
async def test_signature_subscription_and_valid_event_only_request_c1() -> None:
    connection = FakeConnection()
    transport = FakeTransport(connection)
    requester = FakeRequester()
    adapter = stream(transport, requester)
    runner = asyncio.create_task(adapter.run())

    auth = await receive_json(connection)
    timestamp = auth["timestamp"]
    expected = hmac.new(
        SECRET.encode("ascii"),
        f"{timestamp}GET/v2/websocket".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    assert auth == {
        "action": "authenticate",
        "key": KEY,
        "signature": expected,
        "timestamp": 1796644800000,
        "window": 10_000,
    }
    assert requester.reasons.empty()
    connection.frame({"event": "authenticate", "authenticated": True})
    await receive_json(connection)
    assert requester.reasons.empty()
    connection.frame({"event": "subscribed", "subscriptions": {"account": list(MARKETS)}})
    assert await asyncio.wait_for(requester.reasons.get(), timeout=1) == (
        ReconciliationTriggerReason.SUBSCRIBED
    )
    assert adapter.active

    connection.frame({"event": "unknown", "market": "BTC-EUR", "orderId": "x"})
    connection.frame({"event": [], "market": "BTC-EUR", "orderId": "x"})
    connection.frame({"event": "fill", "market": "DOGE-EUR", "orderId": "x"})
    connection.frame({"event": "order", "market": "BTC-EUR"})
    connection.frame(
        {"event": "fill", "market": "ETH-EUR", "orderId": "exchange-id", "fillId": "ignored"}
    )
    assert await asyncio.wait_for(requester.reasons.get(), timeout=1) == (
        ReconciliationTriggerReason.ACCOUNT_EVENT
    )
    assert requester.reasons.empty()
    assert adapter.protocol_errors == {
        AccountStreamCategory.UNKNOWN_EVENT: 2,
        AccountStreamCategory.UNEXPECTED_MARKET: 1,
        AccountStreamCategory.INVALID_PAYLOAD: 1,
    }
    await adapter.stop()
    await runner
    assert connection.closed
    assert not adapter.active
    assert transport.urls == ["wss://ws.bitvavo.com/v2/"]


@pytest.mark.parametrize(
    "auth_frame",
    [
        {"event": "authenticate", "authenticated": False},
        {"errorCode": 302},
        {"errorCode": 304},
        {"event": "error", "errorCode": 999, "message": SECRET},
    ],
)
@pytest.mark.asyncio
async def test_authentication_rejection_stops_without_subscribe_or_rest(
    auth_frame: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    connection = FakeConnection()
    requester = FakeRequester()
    adapter = stream(FakeTransport(connection), requester)
    caplog.set_level(logging.DEBUG)
    runner = asyncio.create_task(adapter.run())
    await receive_json(connection)
    connection.frame(auth_frame)

    with pytest.raises(AccountStreamError, match="auth_rejected") as raised:
        await runner

    assert connection.sent.empty()
    assert requester.reasons.empty()
    assert adapter.protocol_errors == {AccountStreamCategory.AUTH_REJECTED: 1}
    assert KEY not in str(raised.value)
    assert SECRET not in str(raised.value)
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_incomplete_subscription_ack_never_requests_reconciliation() -> None:
    connection = FakeConnection()
    requester = FakeRequester()
    held_sleep = HeldSleep()
    adapter = stream(FakeTransport(connection), requester, sleep=held_sleep)
    runner = asyncio.create_task(adapter.run())
    await receive_json(connection)
    connection.frame({"event": "authenticate", "authenticated": True})
    await receive_json(connection)
    connection.frame({"event": "subscribed", "subscriptions": {"account": ["BTC-EUR"]}})
    await asyncio.wait_for(held_sleep.started.wait(), timeout=1)

    assert requester.reasons.empty()
    assert not adapter.active
    assert adapter.protocol_errors == {AccountStreamCategory.SUBSCRIBE_REJECTED: 1}
    await adapter.stop()
    held_sleep.release.set()
    await runner


@pytest.mark.asyncio
async def test_reconnect_resubscribes_and_requests_c1_without_an_event() -> None:
    first, second = FakeConnection(), FakeConnection()
    requester = FakeRequester()
    adapter = stream(FakeTransport(first, second), requester)
    runner = asyncio.create_task(adapter.run())
    await acknowledge(first)
    assert await asyncio.wait_for(requester.reasons.get(), timeout=1) == (
        ReconciliationTriggerReason.SUBSCRIBED
    )
    first.incoming.put_nowait(TransportClosedError("closed"))
    await acknowledge(second)

    assert await asyncio.wait_for(requester.reasons.get(), timeout=1) == (
        ReconciliationTriggerReason.RESUBSCRIBED
    )
    await adapter.stop()
    await runner


@pytest.mark.asyncio
async def test_websocket_rate_limit_uses_distinct_cooldown() -> None:
    connection = FakeConnection()
    requester = FakeRequester()
    held_sleep = HeldSleep()
    adapter = stream(FakeTransport(connection), requester, sleep=held_sleep)
    runner = asyncio.create_task(adapter.run())
    await receive_json(connection)
    connection.frame({"errorCode": 105})
    await asyncio.wait_for(held_sleep.started.wait(), timeout=1)

    assert requester.reasons.empty()
    assert adapter.protocol_errors == {AccountStreamCategory.WEBSOCKET_RATE_LIMITED: 1}
    await adapter.stop()
    held_sleep.release.set()
    await runner


@pytest.mark.asyncio
async def test_http_handshake_rate_limit_uses_websocket_cooldown() -> None:
    requester = FakeRequester()
    held_sleep = HeldSleep()
    adapter = stream(
        FakeTransport(TransportRateLimitedError("handshake rate limited")),
        requester,
        sleep=held_sleep,
    )
    runner = asyncio.create_task(adapter.run())
    await asyncio.wait_for(held_sleep.started.wait(), timeout=1)

    assert requester.reasons.empty()
    assert adapter.protocol_errors == {AccountStreamCategory.WEBSOCKET_RATE_LIMITED: 1}
    await adapter.stop()
    held_sleep.release.set()
    await runner


@pytest.mark.asyncio
async def test_handshake_timeout_reconnects_without_requesting_c1() -> None:
    connection = FakeConnection()
    requester = FakeRequester()
    held_sleep = HeldSleep()
    adapter = stream(
        FakeTransport(connection),
        requester,
        sleep=held_sleep,
        handshake_timeout=0.05,
    )
    runner = asyncio.create_task(adapter.run())
    await receive_json(connection)
    await asyncio.wait_for(held_sleep.started.wait(), timeout=1)

    assert requester.reasons.empty()
    assert not adapter.active
    await adapter.stop()
    held_sleep.release.set()
    await runner


@pytest.mark.asyncio
async def test_private_transport_logger_suppresses_auth_frames_on_localhost(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    observed: list[dict[str, object]] = []

    async def server_handler(connection: ServerConnection) -> None:
        auth = json.loads(await connection.recv())
        observed.append(auth)
        await connection.send(json.dumps({"event": "authenticate", "authenticated": True}))
        await connection.recv()
        await connection.send(
            json.dumps({"event": "subscribed", "subscriptions": {"account": list(MARKETS)}})
        )
        await connection.send(
            json.dumps(
                {
                    "event": "order",
                    "market": "BTC-EUR",
                    "orderId": "private-account-frame-marker",
                }
            )
        )
        await connection.wait_closed()

    wire_server_logger = logging.Logger("tests.private_account_stream_server")
    wire_server_logger.disabled = True
    wire_server_logger.propagate = False
    async with serve(server_handler, "127.0.0.1", 0, logger=wire_server_logger) as server:
        host, port = next(iter(server.sockets)).getsockname()[:2]
        monkeypatch.setattr(account_stream_module, "ACCOUNT_STREAM_URL", f"ws://{host}:{port}/")
        requester = FakeRequester()
        caplog.set_level(logging.DEBUG)
        adapter = BitvavoAccountStream(
            api_key=SecretStr(KEY),
            api_secret=SecretStr(SECRET),
            markets=MARKETS,
            requester=requester,
            clock=lambda: NOW,
            handshake_timeout=2,
        )
        runner = asyncio.create_task(adapter.run())
        assert await asyncio.wait_for(requester.reasons.get(), timeout=2) == (
            ReconciliationTriggerReason.SUBSCRIBED
        )
        assert await asyncio.wait_for(requester.reasons.get(), timeout=2) == (
            ReconciliationTriggerReason.ACCOUNT_EVENT
        )
        await adapter.stop()
        await runner

    assert observed and observed[0]["key"] == KEY
    signature = observed[0]["signature"]
    assert isinstance(signature, str)
    assert isinstance(adapter._transport, WebsocketsTransport)
    assert adapter._transport._logger is not None
    assert adapter._transport._logger.disabled
    assert KEY not in caplog.text
    assert SECRET not in caplog.text
    assert signature not in caplog.text
    assert "private-account-frame-marker" not in caplog.text
    assert KEY not in repr(adapter)
    assert SECRET not in repr(adapter)
    assert not hasattr(adapter, "record_fill")
    assert not hasattr(adapter, "submit_order")


def test_real_websocket_transport_injection_is_rejected() -> None:
    requester = FakeRequester()
    with pytest.raises(ValueError, match="non-network fake transport"):
        stream(WebsocketsTransport(), requester)


def test_invalid_markets_are_rejected() -> None:
    requester = FakeRequester()
    for markets in ((), ("BTC-EUR", "BTC-EUR"), ("*",), ("BTC-USD",)):
        with pytest.raises(ValueError, match="explicit EUR markets"):
            stream(FakeTransport(), requester, markets=markets)
