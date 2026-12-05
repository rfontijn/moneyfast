import asyncio
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.websockets import WebSocketDisconnect

from app.api.v1 import events
from app.api.v1.events import (
    HEARTBEAT,
    SIGNALS_CHANGED,
    Fingerprint,
    StreamTiming,
    get_stream_timing,
    run_event_stream,
    signals_fingerprint,
)
from app.application import create_app
from app.core.config import Settings
from app.domain.market import InstrumentId, TimeFrame
from app.scanner.models import ScanTarget
from app.scanner.runtime import ScannerRuntime
from app.scanner.service import ScannerService
from app.signals.latest import LatestSignalItem, LatestSignals, LatestSignalStatus

STREAM_TOKEN = "s" * 43
PATH = "/api/v1/events"
NOW = datetime(2026, 1, 5, 10, 1, 12, tzinfo=UTC)
SCAN_ID = UUID("00000000-0000-4000-8000-0000000000aa")
OTHER_SCAN_ID = UUID("00000000-0000-4000-8000-0000000000bb")
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
TARGET = ScanTarget(instrument_id=BTC, source="bitvavo", timeframe=TimeFrame.M1)


def latest(
    *, scan_id: UUID = SCAN_ID, checked_at: datetime = NOW, reasons: tuple[str, ...] = ()
) -> LatestSignals:
    item = LatestSignalItem(target=TARGET, status=LatestSignalStatus.NOT_CURRENT, reasons=reasons)
    return LatestSignals(
        scan_id=scan_id,
        as_of=NOW,
        checked_at=checked_at,
        strategy_id="ema_trend_rsi",
        strategy_version="1.0.0",
        items=(item,),
    )


def unavailable(code: str) -> HTTPException:
    return HTTPException(503, detail={"code": code})


def fingerprints(
    monkeypatch: pytest.MonkeyPatch, *states: LatestSignals | HTTPException
) -> list[Fingerprint]:
    """Fingerprints of scripted latest-signals states, through the real stream logic."""
    pending = list(states)

    def current(scanner: ScannerRuntime) -> LatestSignals:
        state = pending.pop(0)
        if isinstance(state, HTTPException):
            raise state
        return state

    monkeypatch.setattr(events, "current_latest_signals", current)
    scanner = MagicMock(spec=ScannerRuntime)
    return [signals_fingerprint(scanner) for _ in states]


class FakeConnection:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def receive(self) -> dict[str, Any]:
        return await self.incoming.get()


class StepClock:
    """Fake sleep: after ``steps`` polls the client disconnects and time stops."""

    def __init__(self, connection: FakeConnection, steps: int) -> None:
        self.connection = connection
        self.steps = steps
        self.calls = 0
        self.cancelled = False

    async def sleep(self, seconds: float) -> None:
        self.calls += 1
        if self.calls > self.steps:
            self.connection.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise


def scripted(*states: Fingerprint) -> Callable[[], Fingerprint]:
    pending = list(states)
    return lambda: pending.pop(0)


async def stream(states: list[Fingerprint], poll: float = 5, heartbeat: float = 10) -> list[str]:
    connection = FakeConnection()
    clock = StepClock(connection, steps=len(states) - 1)
    timing = StreamTiming(poll_seconds=poll, heartbeat_seconds=heartbeat, sleep=clock.sleep)
    code = await asyncio.wait_for(run_event_stream(connection, scripted(*states), timing), 5)
    assert code is None
    assert clock.cancelled
    return connection.sent


A: Fingerprint = ("available", "a")
B: Fingerprint = ("available", "b")
OFF: Fingerprint = ("unavailable", "no_scan_available")


@pytest.mark.asyncio
async def test_first_message_is_an_invalidation() -> None:
    assert await stream([A]) == [SIGNALS_CHANGED]


@pytest.mark.asyncio
async def test_unchanged_state_sends_only_heartbeats_at_most_every_ten_seconds() -> None:
    # Polls at 5, 10, 15, 20 and 25 s after the first invalidation.
    sent = await stream([A, A, A, A, A, A])
    assert sent == [SIGNALS_CHANGED, HEARTBEAT, HEARTBEAT]


@pytest.mark.asyncio
async def test_changes_send_one_invalidation_each_and_reset_the_heartbeat() -> None:
    sent = await stream([A, B, B, OFF, OFF, A])
    assert sent == [SIGNALS_CHANGED, SIGNALS_CHANGED, SIGNALS_CHANGED, SIGNALS_CHANGED]


@pytest.mark.asyncio
async def test_client_message_closes_with_policy_violation() -> None:
    connection = FakeConnection()
    connection.incoming.put_nowait({"type": "websocket.receive", "text": "subscribe"})

    async def never(seconds: float) -> None:
        await asyncio.Event().wait()

    timing = StreamTiming(sleep=never)
    code = await asyncio.wait_for(run_event_stream(connection, scripted(A), timing), 5)
    assert code == 1008


@pytest.mark.asyncio
async def test_unexpected_failure_closes_with_internal_error_without_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = FakeConnection()

    def broken() -> Fingerprint:
        raise RuntimeError("secret detail")

    code = await asyncio.wait_for(run_event_stream(connection, broken, StreamTiming()), 5)
    assert code == 1011
    assert connection.sent == []
    assert "secret detail" not in caplog.text


@pytest.mark.asyncio
async def test_shutdown_cancellation_tears_down_the_poll_timer() -> None:
    connection = FakeConnection()
    sleeping = asyncio.Event()
    timer_cancelled = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        sleeping.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            timer_cancelled.set()
            raise

    task = asyncio.create_task(
        run_event_stream(connection, scripted(A), StreamTiming(sleep=blocking_sleep))
    )
    await asyncio.wait_for(sleeping.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert timer_cancelled.is_set()
    assert connection.sent == [SIGNALS_CHANGED]


def test_timing_keeps_heartbeats_within_fifteen_seconds() -> None:
    for poll, heartbeat in ((0, 10), (5, 15), (10, 5)):
        with pytest.raises(ValueError):
            StreamTiming(poll_seconds=poll, heartbeat_seconds=heartbeat)


def test_checked_at_alone_does_not_change_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = fingerprints(
        monkeypatch, latest(), latest(checked_at=NOW + timedelta(seconds=30))
    )
    assert first == second


def test_status_change_with_the_same_scan_id_changes_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = fingerprints(monkeypatch, latest(), latest(reasons=("result_too_old",)))
    assert first != second


def test_new_scan_id_changes_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = fingerprints(monkeypatch, latest(), latest(scan_id=OTHER_SCAN_ID))
    assert first != second


def test_unavailable_and_recovered_scanner_change_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before, off, failed, after = fingerprints(
        monkeypatch,
        latest(),
        unavailable("no_scan_available"),
        unavailable("last_scan_failed"),
        latest(),
    )
    assert off == ("unavailable", "no_scan_available")
    assert failed == ("unavailable", "last_scan_failed")
    assert len({before, off, failed}) == 3
    assert after == before


def test_settings_are_disabled_by_default(settings: Settings) -> None:
    assert settings.realtime_events_enabled is False
    assert settings.realtime_events_token is None


@pytest.mark.parametrize(
    "token",
    [None, "short", "x" * 42, "has space" + "x" * 40],
)
def test_enabled_settings_fail_closed_without_a_valid_distinct_token(
    settings: Settings, token: str | None
) -> None:
    values = settings.model_dump() | {
        "realtime_events_enabled": True,
        "realtime_events_token": None if token is None else SecretStr(token),
    }
    with pytest.raises(ValidationError) as error:
        Settings(**values)
    if token is not None:
        assert token not in str(error.value)


@pytest.mark.parametrize("credential", ["paper_trading_operator_token", "database_password"])
def test_stream_token_must_differ_from_other_credentials(
    settings: Settings, credential: str
) -> None:
    values = settings.model_dump() | {
        "realtime_events_enabled": True,
        "realtime_events_token": SecretStr(STREAM_TOKEN),
        credential: SecretStr(STREAM_TOKEN),
    }
    with pytest.raises(ValidationError) as error:
        Settings(**values)
    assert STREAM_TOKEN not in str(error.value)


@pytest.fixture
def enabled_settings(settings: Settings) -> Settings:
    return Settings(
        **(
            settings.model_dump()
            | {"realtime_events_enabled": True, "realtime_events_token": SecretStr(STREAM_TOKEN)}
        )
    )


@pytest.fixture
def events_app(enabled_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr("app.application.configure_logging", MagicMock())
    return create_app(enabled_settings)


@pytest.fixture
def sync_client(events_app: FastAPI) -> Iterator[TestClient]:
    # No lifespan: the scanner is supplied by each test.
    yield TestClient(events_app)


def test_route_is_not_registered_when_disabled(app: FastAPI) -> None:
    app.state.scanner = MagicMock(spec=ScannerRuntime)
    assert PATH not in {getattr(route, "path", None) for route in app.routes}
    with pytest.raises(WebSocketDisconnect):
        with TestClient(app).websocket_connect(
            PATH, headers={"Authorization": f"Bearer {STREAM_TOKEN}"}
        ):
            pass
    assert app.state.scanner.mock_calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Basic {STREAM_TOKEN}"},
        {"Authorization": STREAM_TOKEN},
    ],
)
def test_handshake_without_valid_token_is_rejected_before_scanner_work(
    events_app: FastAPI, sync_client: TestClient, headers: dict[str, str]
) -> None:
    scanner = MagicMock(spec=ScannerRuntime)
    events_app.state.scanner = scanner
    with pytest.raises(WebSocketDisconnect) as rejected:
        with sync_client.websocket_connect(PATH, headers=headers):
            pass
    assert rejected.value.code == 1008
    assert scanner.mock_calls == []


def test_token_in_query_string_is_not_accepted(
    events_app: FastAPI, sync_client: TestClient
) -> None:
    events_app.state.scanner = MagicMock(spec=ScannerRuntime)
    with pytest.raises(WebSocketDisconnect):
        with sync_client.websocket_connect(f"{PATH}?token={STREAM_TOKEN}"):
            pass


def test_authenticated_client_receives_an_invalidation_and_disconnects_cleanly(
    events_app: FastAPI, sync_client: TestClient
) -> None:
    async def never(seconds: float) -> None:
        await asyncio.Event().wait()

    events_app.state.scanner = ScannerRuntime(False, MagicMock(spec=ScannerService))
    events_app.dependency_overrides[get_stream_timing] = lambda: StreamTiming(sleep=never)
    with sync_client.websocket_connect(
        PATH, headers={"Authorization": f"Bearer {STREAM_TOKEN}"}
    ) as websocket:
        assert websocket.receive_json() == {"version": 1, "type": "signals.changed"}


def test_websocket_route_is_not_in_openapi(sync_client: TestClient) -> None:
    assert PATH not in sync_client.get("/openapi.json").json()["paths"]
