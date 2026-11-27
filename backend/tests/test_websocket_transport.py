"""WebsocketsTransport against a local loopback server; no external network."""

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.http11 import Request, Response

from app.market_data.transport import (
    TransportClosedError,
    TransportError,
    TransportRateLimitedError,
    WebsocketsTransport,
)

pytestmark = pytest.mark.asyncio


async def echo_then_close(connection: ServerConnection) -> None:
    async for message in connection:
        assert isinstance(message, str)
        if message == "close":
            await connection.close()
            return
        await connection.send(f"echo:{message}")


def url(server: Server) -> str:
    host, port = next(iter(server.sockets)).getsockname()[:2]
    return f"ws://{host}:{port}/"


@pytest_asyncio.fixture
async def server() -> AsyncIterator[Server]:
    async with serve(echo_then_close, "127.0.0.1", 0) as running:
        yield running


async def test_send_receive_and_server_close(server: Server) -> None:
    connection = await WebsocketsTransport(open_timeout=2).connect(url(server))

    await connection.send("hello")
    assert await connection.receive() == "echo:hello"
    await connection.send("close")
    with pytest.raises(TransportClosedError):
        await connection.receive()
    await connection.close()


async def test_refused_connection_is_a_transport_error() -> None:
    async with serve(echo_then_close, "127.0.0.1", 0) as running:
        address = url(running)
    with pytest.raises(TransportError):
        await WebsocketsTransport(open_timeout=2).connect(address)


@pytest.mark.parametrize(
    ("status", "error"), [(429, TransportRateLimitedError), (503, TransportError)]
)
async def test_handshake_rejection_is_mapped(status: int, error: type[TransportError]) -> None:
    def reject(connection: ServerConnection, request: Request) -> Response:
        return connection.respond(status, "rejected\n")

    async with serve(echo_then_close, "127.0.0.1", 0, process_request=reject) as running:
        with pytest.raises(error) as raised:
            await WebsocketsTransport(open_timeout=2).connect(url(running))

    assert isinstance(raised.value, TransportRateLimitedError) is (status == 429)


async def test_open_timeout_is_a_transport_error() -> None:
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(5)
        writer.close()

    tcp = await asyncio.start_server(silent, "127.0.0.1", 0)
    host, port = tcp.sockets[0].getsockname()[:2]
    try:
        with pytest.raises(TransportError):
            await WebsocketsTransport(open_timeout=0.2).connect(f"ws://{host}:{port}/")
    finally:
        tcp.close()
