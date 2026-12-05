"""Opt-in, read-only realtime invalidation stream for trusted server-to-server consumers.

The stream carries no data. It only tells a consumer that the latest signals snapshot
changed (``signals.changed``) or that the stream is still alive (``heartbeat``); the
consumer reloads the full snapshot from ``GET /api/v1/signals/latest``.
"""

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketException, status
from starlette.websockets import WebSocketDisconnect

from app.api.v1.signals import current_latest_signals
from app.core.config import Settings
from app.scanner.runtime import ScannerRuntime

logger = logging.getLogger(__name__)

EVENT_VERSION = 1
SIGNALS_CHANGED = json.dumps(
    {"version": EVENT_VERSION, "type": "signals.changed"}, separators=(",", ":")
)
HEARTBEAT = json.dumps({"version": EVENT_VERSION, "type": "heartbeat"}, separators=(",", ":"))

Fingerprint = tuple[str, str]


@dataclass(frozen=True)
class StreamTiming:
    """Per-connection polling cadence; a heartbeat follows at most this long of silence."""

    poll_seconds: float = 5.0
    heartbeat_seconds: float = 10.0
    sleep: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep)

    def __post_init__(self) -> None:
        if self.poll_seconds <= 0 or not self.poll_seconds <= self.heartbeat_seconds < 15:
            raise ValueError("Require 0 < poll_seconds <= heartbeat_seconds < 15")


class EventConnection(Protocol):
    async def send_text(self, data: str) -> None: ...

    async def receive(self) -> Any: ...


def signals_fingerprint(scanner: ScannerRuntime) -> Fingerprint:
    """Presentation-relevant state of the latest signals, built by the same logic as REST.

    ``checked_at`` changes on every read and is excluded; scan ID, item status, reasons,
    evaluations and signals are included, as is the unavailability code of a ``503``.
    """
    try:
        latest = current_latest_signals(scanner)
    except HTTPException as exc:
        detail = exc.detail
        code = detail.get("code") if isinstance(detail, dict) else None
        return ("unavailable", str(code))
    payload = latest.model_dump_json(exclude={"checked_at"})
    return ("available", hashlib.sha256(payload.encode("utf-8")).hexdigest())


async def run_event_stream(
    connection: EventConnection,
    read_fingerprint: Callable[[], Fingerprint],
    timing: StreamTiming,
) -> int | None:
    """Stream invalidations until disconnect; returns a close code, or ``None`` if gone."""

    async def publish() -> None:
        last = read_fingerprint()
        # A new consumer always reloads first; REST supplies the full snapshot.
        await connection.send_text(SIGNALS_CHANGED)
        silent = 0.0
        while True:
            await timing.sleep(timing.poll_seconds)
            current = read_fingerprint()
            silent += timing.poll_seconds
            if current != last:
                last = current
                await connection.send_text(SIGNALS_CHANGED)
                silent = 0.0
            elif silent >= timing.heartbeat_seconds:
                await connection.send_text(HEARTBEAT)
                silent = 0.0

    async def watch() -> bool:
        """True if the client sent a message: the stream accepts no client commands."""
        message = await connection.receive()
        return bool(message.get("type") != "websocket.disconnect")

    publisher = asyncio.create_task(publish())
    watcher = asyncio.create_task(watch())
    try:
        done, _ = await asyncio.wait({publisher, watcher}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (publisher, watcher):
            task.cancel()
        # wait() instead of gather(): with gather() a server shutdown cancellation that
        # races the disconnect could escape the server's cancel scope.
        await asyncio.wait((publisher, watcher))
        for task in (publisher, watcher):
            if not task.cancelled():
                task.exception()
    if watcher in done:
        if watcher.exception() is not None:
            return None
        return status.WS_1008_POLICY_VIOLATION if watcher.result() else None
    error = publisher.exception()
    if error is None or isinstance(error, (WebSocketDisconnect, OSError)):
        return None
    logger.error(
        "Realtime event stream failed",
        extra={"event": "realtime_events_failed", "error_type": type(error).__name__},
    )
    return status.WS_1011_INTERNAL_ERROR


def _settings(websocket: WebSocket) -> Settings:
    settings = getattr(websocket.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("Application settings have not been initialized")
    return settings


async def require_stream_token(websocket: WebSocket) -> None:
    """Reject the handshake before any scanner work unless the bearer token matches."""
    expected = _settings(websocket).realtime_events_token
    scheme, _, supplied = websocket.headers.get("authorization", "").partition(" ")
    if (
        expected is None
        or scheme.lower() != "bearer"
        or not secrets.compare_digest(
            supplied.strip().encode("utf-8"), expected.get_secret_value().encode("utf-8")
        )
    ):
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)


def get_event_scanner(websocket: WebSocket) -> ScannerRuntime:
    scanner = getattr(websocket.app.state, "scanner", None)
    if not isinstance(scanner, ScannerRuntime):
        raise RuntimeError("Scanner resources have not been initialized")
    return scanner


def get_stream_timing() -> StreamTiming:
    return StreamTiming()


# Route-level dependencies are resolved before parameter dependencies.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_stream_token)])


@router.websocket("/events")
async def events(
    websocket: WebSocket,
    scanner: Annotated[ScannerRuntime, Depends(get_event_scanner)],
    timing: Annotated[StreamTiming, Depends(get_stream_timing)],
) -> None:
    await websocket.accept()
    close_code = await run_event_stream(websocket, lambda: signals_fingerprint(scanner), timing)
    if close_code is not None:
        try:
            await websocket.close(code=close_code)
        except RuntimeError, WebSocketDisconnect, OSError:
            pass
