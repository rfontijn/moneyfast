"""Read-only Bitvavo account WebSocket; account messages only request REST reconciliation."""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, TypeVar

from pydantic import SecretStr
from websockets.exceptions import WebSocketException

from app.live_trading.reconciliation_trigger import ReconciliationTriggerReason
from app.market_data.transport import (
    TransportError,
    TransportRateLimitedError,
    WebSocketConnection,
    WebsocketsTransport,
    WebSocketTransport,
)

ACCOUNT_STREAM_URL = "wss://ws.bitvavo.com/v2/"
WEBSOCKET_PATH = "/v2/websocket"
AUTH_WINDOW_MS = 10_000
DEFAULT_HANDSHAKE_TIMEOUT = 10.0
MAX_HANDSHAKE_TIMEOUT = 30.0
DEFAULT_RECONNECT_BACKOFF = 1.0
MAX_RECONNECT_BACKOFF = 30.0
DEFAULT_RATE_LIMIT_COOLDOWN = 60.0
MAX_RATE_LIMIT_COOLDOWN = 300.0
_MARKET = re.compile(r"^[A-Z0-9]{1,20}-EUR$")
_ORDER_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class AccountStreamCategory(StrEnum):
    INVALID_PAYLOAD = "invalid_payload"
    UNKNOWN_EVENT = "unknown_event"
    UNEXPECTED_MARKET = "unexpected_market"
    ERROR_FRAME = "error_frame"
    AUTH_REJECTED = "auth_rejected"
    SUBSCRIBE_REJECTED = "subscribe_rejected"
    CONNECTION_UNAVAILABLE = "connection_unavailable"
    WEBSOCKET_RATE_LIMITED = "websocket_rate_limited"


class AccountStreamError(Exception):
    """A fixed safe account-stream failure category, never an exchange frame."""

    def __init__(self, category: AccountStreamCategory) -> None:
        self.category = category
        super().__init__(category.value)


class ReconcileRequester(Protocol):
    def request(self, reason: ReconciliationTriggerReason) -> None: ...


class _ProtocolFailure(Exception):
    def __init__(self, category: AccountStreamCategory) -> None:
        self.category = category


class _AuthenticationRejected(Exception):
    pass


class _WebSocketRateLimited(Exception):
    pass


class _Stopped(Exception):
    pass


def _private_wire_transport(handshake_timeout: float) -> WebsocketsTransport:
    wire_logger = logging.Logger("live.account_stream.private_wire")
    wire_logger.disabled = True
    wire_logger.propagate = False
    return WebsocketsTransport(
        open_timeout=handshake_timeout,
        logger=wire_logger,
    )


class BitvavoAccountStream:
    """Authenticate and subscribe to explicit EUR markets; never parse fill or order values."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        api_secret: SecretStr,
        markets: tuple[str, ...],
        requester: ReconcileRequester,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        reconnect_backoff: float = DEFAULT_RECONNECT_BACKOFF,
        max_reconnect_backoff: float = MAX_RECONNECT_BACKOFF,
        websocket_rate_limit_cooldown: float = DEFAULT_RATE_LIMIT_COOLDOWN,
        transport: WebSocketTransport | None = None,
    ) -> None:
        self._validate_duration(
            "handshake_timeout", handshake_timeout, minimum=0, maximum=MAX_HANDSHAKE_TIMEOUT
        )
        self._validate_duration(
            "reconnect_backoff", reconnect_backoff, minimum=0, maximum=MAX_RECONNECT_BACKOFF
        )
        self._validate_duration(
            "max_reconnect_backoff",
            max_reconnect_backoff,
            minimum=0,
            maximum=MAX_RECONNECT_BACKOFF,
        )
        self._validate_duration(
            "websocket_rate_limit_cooldown",
            websocket_rate_limit_cooldown,
            minimum=0,
            maximum=MAX_RATE_LIMIT_COOLDOWN,
        )
        if reconnect_backoff == 0 or max_reconnect_backoff < reconnect_backoff:
            raise ValueError("reconnect backoff must be positive and no greater than its maximum")
        if websocket_rate_limit_cooldown == 0:
            raise ValueError("websocket_rate_limit_cooldown must be positive")
        for credential in (api_key.get_secret_value(), api_secret.get_secret_value()):
            if not credential or not credential.isascii() or not credential.isprintable():
                raise ValueError("Bitvavo credentials must be non-empty printable ASCII")
        if (
            not isinstance(markets, tuple)
            or not markets
            or any(
                not isinstance(market, str) or not _MARKET.fullmatch(market) for market in markets
            )
            or len(set(markets)) != len(markets)
        ):
            raise ValueError("markets must be unique explicit EUR markets")
        if isinstance(transport, WebsocketsTransport):
            raise ValueError("inject only a non-network fake transport")
        self._key = api_key
        self._secret = api_secret
        self._markets = markets
        self._market_set = frozenset(markets)
        self._requester = requester
        self._clock = clock
        self._sleep = sleep
        self._handshake_timeout = handshake_timeout
        self._reconnect_backoff = reconnect_backoff
        self._max_reconnect_backoff = max_reconnect_backoff
        self._rate_limit_cooldown = websocket_rate_limit_cooldown
        self._transport = (
            _private_wire_transport(handshake_timeout) if transport is None else transport
        )
        self._connection: WebSocketConnection | None = None
        self._stop_event = asyncio.Event()
        self._run_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._active = False
        self.protocol_errors: dict[AccountStreamCategory, int] = {}

    @staticmethod
    def _validate_duration(name: str, value: float, *, minimum: float, maximum: float) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= minimum
            or value > maximum
        ):
            raise ValueError(f"{name} must be greater than {minimum} and at most {maximum}")

    def __repr__(self) -> str:
        return f"BitvavoAccountStream(markets={self._markets!r})"

    @property
    def active(self) -> bool:
        return self._active

    @staticmethod
    def _timestamp_ms(value: datetime) -> int:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("account stream clock must return UTC-aware datetimes")
        delta = value - _EPOCH
        timestamp = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
        if timestamp <= 0:
            raise ValueError("account stream clock must return a positive UTC timestamp")
        return timestamp

    def _auth_frame(self) -> str:
        timestamp = self._timestamp_ms(self._clock())
        signature = hmac.new(
            self._secret.get_secret_value().encode("ascii"),
            f"{timestamp}GET{WEBSOCKET_PATH}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return json.dumps(
            {
                "action": "authenticate",
                "key": self._key.get_secret_value(),
                "signature": signature,
                "timestamp": timestamp,
                "window": AUTH_WINDOW_MS,
            },
            separators=(",", ":"),
        )

    def _subscribe_frame(self) -> str:
        return json.dumps(
            {
                "action": "subscribe",
                "channels": [{"name": "account", "markets": list(self._markets)}],
            },
            separators=(",", ":"),
        )

    async def _stoppable(self, operation: Awaitable[_T], timeout: float | None) -> _T:
        operation_task = asyncio.ensure_future(operation)
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                (operation_task, stop_task),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done and self._stop_event.is_set():
                raise _Stopped
            if operation_task not in done:
                raise TimeoutError
            return operation_task.result()
        finally:
            for task in (operation_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(operation_task, stop_task, return_exceptions=True)

    async def _pause(self, seconds: float) -> bool:
        try:
            await self._stoppable(self._sleep(seconds), None)
        except _Stopped:
            return False
        return not self._stop_event.is_set()

    async def _frame(
        self, connection: WebSocketConnection, *, handshake: bool = False
    ) -> dict[str, object]:
        try:
            raw = await self._stoppable(
                connection.receive(),
                self._handshake_timeout if handshake else None,
            )
        except _Stopped:
            raise
        except TimeoutError:
            raise
        if not isinstance(raw, str):
            raise _ProtocolFailure(AccountStreamCategory.INVALID_PAYLOAD)
        try:
            value = json.loads(raw)
        except json.JSONDecodeError, RecursionError:
            raise _ProtocolFailure(AccountStreamCategory.INVALID_PAYLOAD) from None
        if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
            raise _ProtocolFailure(AccountStreamCategory.INVALID_PAYLOAD)
        return value

    @staticmethod
    def _error_code(frame: dict[str, object]) -> int | None:
        code = frame.get("errorCode")
        return code if type(code) is int else None

    @staticmethod
    def _check_remote_error(frame: dict[str, object], *, authenticating: bool = False) -> None:
        code = BitvavoAccountStream._error_code(frame)
        if code == 105:
            raise _WebSocketRateLimited
        if "errorCode" in frame or frame.get("event") == "error":
            if authenticating:
                raise _AuthenticationRejected
            raise _ProtocolFailure(AccountStreamCategory.ERROR_FRAME)

    async def _authenticate(self, connection: WebSocketConnection) -> None:
        await connection.send(self._auth_frame())
        frame = await self._frame(connection, handshake=True)
        self._check_remote_error(frame, authenticating=True)
        if frame.get("event") != "authenticate":
            raise _ProtocolFailure(AccountStreamCategory.INVALID_PAYLOAD)
        if frame.get("authenticated") is not True:
            raise _AuthenticationRejected

    async def _subscribe(self, connection: WebSocketConnection) -> None:
        await connection.send(self._subscribe_frame())
        frame = await self._frame(connection, handshake=True)
        self._check_remote_error(frame)
        subscriptions = frame.get("subscriptions")
        account_markets = subscriptions.get("account") if isinstance(subscriptions, dict) else None
        if (
            frame.get("event") != "subscribed"
            or not isinstance(subscriptions, dict)
            or set(subscriptions) != {"account"}
            or not isinstance(account_markets, list)
            or any(not isinstance(market, str) for market in account_markets)
            or len(account_markets) != len(self._markets)
            or set(account_markets) != self._market_set
        ):
            raise _ProtocolFailure(AccountStreamCategory.SUBSCRIBE_REJECTED)

    def _record_protocol_error(self, category: AccountStreamCategory) -> None:
        self.protocol_errors[category] = self.protocol_errors.get(category, 0) + 1
        logger.warning(
            "Bitvavo account stream protocol frame rejected",
            extra={"category": category.value},
        )

    def _handle_event(self, frame: dict[str, object]) -> None:
        event = frame.get("event")
        if not isinstance(event, str) or event not in {"order", "fill"}:
            self._record_protocol_error(
                AccountStreamCategory.ERROR_FRAME
                if event == "error" or "errorCode" in frame
                else AccountStreamCategory.UNKNOWN_EVENT
            )
            return
        market = frame.get("market")
        order_id = frame.get("orderId")
        if (
            not isinstance(market, str)
            or not isinstance(order_id, str)
            or not _ORDER_ID.fullmatch(order_id)
        ):
            self._record_protocol_error(AccountStreamCategory.INVALID_PAYLOAD)
            return
        if market not in self._market_set:
            self._record_protocol_error(AccountStreamCategory.UNEXPECTED_MARKET)
            return
        self._requester.request(ReconciliationTriggerReason.ACCOUNT_EVENT)

    async def _close_connection(self, connection: WebSocketConnection) -> None:
        if self._connection is connection:
            self._connection = None
        self._active = False
        try:
            async with asyncio.timeout(2.0):
                await connection.close()
        except TransportError, TimeoutError, OSError, WebSocketException:
            logger.warning(
                "Bitvavo account stream connection close failed",
                extra={"category": AccountStreamCategory.CONNECTION_UNAVAILABLE.value},
            )

    async def run(self) -> None:
        """Connect until stopped; each valid subscription acknowledgement requests C1."""
        if self._run_task is not None and not self._run_task.done():
            raise RuntimeError("account stream is already running")
        if self._stopped:
            raise RuntimeError("account stream has been stopped")
        self._run_task = asyncio.current_task()
        reconnect_delay = self._reconnect_backoff
        ever_subscribed = False
        try:
            while not self._stop_event.is_set():
                connection: WebSocketConnection | None = None
                try:
                    opened = await self._stoppable(
                        self._transport.connect(ACCOUNT_STREAM_URL), self._handshake_timeout
                    )
                    connection = opened
                    self._connection = connection
                    await self._authenticate(connection)
                    await self._subscribe(connection)
                    self._active = True
                    self._requester.request(
                        ReconciliationTriggerReason.RESUBSCRIBED
                        if ever_subscribed
                        else ReconciliationTriggerReason.SUBSCRIBED
                    )
                    ever_subscribed = True
                    while not self._stop_event.is_set():
                        frame = await self._frame(connection)
                        self._check_remote_error(frame)
                        self._handle_event(frame)
                except _Stopped:
                    return
                except _AuthenticationRejected:
                    self._record_protocol_error(AccountStreamCategory.AUTH_REJECTED)
                    raise AccountStreamError(AccountStreamCategory.AUTH_REJECTED) from None
                except _WebSocketRateLimited:
                    self._record_protocol_error(AccountStreamCategory.WEBSOCKET_RATE_LIMITED)
                    if connection is not None:
                        await self._close_connection(connection)
                    if not await self._pause(self._rate_limit_cooldown):
                        return
                except TransportRateLimitedError:
                    self._record_protocol_error(AccountStreamCategory.WEBSOCKET_RATE_LIMITED)
                    if connection is not None:
                        await self._close_connection(connection)
                    if not await self._pause(self._rate_limit_cooldown):
                        return
                except _ProtocolFailure as error:
                    self._record_protocol_error(error.category)
                    if connection is not None:
                        await self._close_connection(connection)
                    if not await self._pause(reconnect_delay):
                        return
                    reconnect_delay = min(reconnect_delay * 2, self._max_reconnect_backoff)
                except TransportError, TimeoutError, OSError, WebSocketException:
                    if self._stop_event.is_set():
                        return
                    logger.warning(
                        "Bitvavo account stream disconnected",
                        extra={"category": AccountStreamCategory.CONNECTION_UNAVAILABLE.value},
                    )
                    if connection is not None:
                        await self._close_connection(connection)
                    if not await self._pause(reconnect_delay):
                        return
                    reconnect_delay = min(reconnect_delay * 2, self._max_reconnect_backoff)
                finally:
                    if connection is not None and self._connection is connection:
                        await self._close_connection(connection)
        finally:
            self._run_task = None
            self._stopped = self._stop_event.is_set()

    async def stop(self) -> None:
        """Close the socket and await cancellation of any receive or backoff wait."""
        self._stopped = True
        self._stop_event.set()
        connection = self._connection
        if connection is not None:
            await self._close_connection(connection)
        run_task = self._run_task
        if run_task is not None and run_task is not asyncio.current_task():
            await run_task
