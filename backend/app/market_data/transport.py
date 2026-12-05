"""Injectable WebSocket transport so adapters can be tested without a network."""

import asyncio
import logging
from typing import Protocol

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException


class TransportError(Exception):
    """The WebSocket connection could not be established or was lost."""


class TransportClosedError(TransportError):
    pass


class TransportRateLimitedError(TransportError):
    """The server refused the handshake with HTTP 429."""


class WebSocketConnection(Protocol):
    async def send(self, message: str) -> None: ...

    async def receive(self) -> str:
        """Return the next text message; raise TransportClosedError when closed."""
        ...

    async def close(self) -> None: ...


class WebSocketTransport(Protocol):
    async def connect(self, url: str) -> WebSocketConnection: ...


class _WebsocketsConnection:
    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection

    async def send(self, message: str) -> None:
        try:
            await self._connection.send(message)
        except ConnectionClosed as exc:
            raise TransportClosedError("connection closed") from exc

    async def receive(self) -> str:
        try:
            message = await self._connection.recv()
        except ConnectionClosed as exc:
            raise TransportClosedError("connection closed") from exc
        if isinstance(message, bytes):
            return message.decode("utf-8", errors="replace")
        return message

    async def close(self) -> None:
        await self._connection.close()


class WebsocketsTransport:
    """``websockets`` client with protocol-level keepalive pings."""

    def __init__(
        self,
        *,
        open_timeout: float = 10,
        ping_interval: float = 20,
        ping_timeout: float = 20,
        max_message_size: int = 8 * 1024 * 1024,
        logger: logging.Logger | None = None,
    ) -> None:
        self._open_timeout = open_timeout
        self._ping_interval = ping_interval
        self._ping_timeout = ping_timeout
        self._max_message_size = max_message_size
        self._logger = logger

    async def connect(self, url: str) -> WebSocketConnection:
        try:
            connection = await connect(
                url,
                open_timeout=self._open_timeout,
                ping_interval=self._ping_interval,
                ping_timeout=self._ping_timeout,
                max_size=self._max_message_size,
                logger=self._logger,
                # Hosts with both IPv4 and IPv6 addresses can stall on a broken IPv6
                # route; Happy Eyeballs races the address families instead.
                happy_eyeballs_delay=0.25,
            )
        except InvalidStatus as exc:
            if exc.response.status_code == 429:
                raise TransportRateLimitedError("handshake rate limited") from exc
            raise TransportError(f"handshake failed: HTTP {exc.response.status_code}") from exc
        except (OSError, TimeoutError, asyncio.TimeoutError, WebSocketException) as exc:
            raise TransportError(type(exc).__name__) from exc
        return _WebsocketsConnection(connection)
