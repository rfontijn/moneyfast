"""Offline tests for the Bitvavo historical-candle WebSocket provider."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from app.domain.market import InstrumentId, ProviderInstrumentMapping, TimeFrame
from app.market_data.candles.backfill import BackfillProviderError
from app.market_data.providers.bitvavo.historical import BitvavoHistoricalCandleProvider
from app.market_data.transport import TransportError

pytestmark = pytest.mark.asyncio

URL = "wss://example.invalid/v2/"
INSTRUMENT_ID = InstrumentId(uuid4())
START = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
END = START + timedelta(minutes=5)


class FakeConnection:
    def __init__(self, *messages: object) -> None:
        self.messages = list(messages)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def receive(self) -> str:
        if not self.messages:
            await asyncio.Event().wait()
        item = self.messages.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, str) else json.dumps(item)

    async def close(self) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self, connection: FakeConnection | BaseException | None) -> None:
        self.connection = connection

    async def connect(self, url: str) -> FakeConnection:
        assert url == URL
        if self.connection is None:
            await asyncio.Event().wait()
        if isinstance(self.connection, BaseException):
            raise self.connection
        assert isinstance(self.connection, FakeConnection)
        return self.connection


class FakeMappings:
    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping:
        assert instrument_id == INSTRUMENT_ID
        assert source == "bitvavo"
        return ProviderInstrumentMapping(
            instrument_id=instrument_id, source=source, external_id="BTC-EUR"
        )


def provider(connection: FakeConnection | BaseException | None) -> BitvavoHistoricalCandleProvider:
    return BitvavoHistoricalCandleProvider(
        url=URL,
        transport=FakeTransport(connection),
        mappings=FakeMappings(),
        connect_timeout=0.01,
        response_timeout=0.01,
    )


def response(candles: list[list[object]], **extra: object) -> dict[str, object]:
    return {
        "action": "getCandles",
        "requestId": 1,
        "response": candles,
        **extra,
    }


async def test_request_uses_exact_window_and_provider_data_is_sorted() -> None:
    rows = [
        [
            _epoch_ms(START + timedelta(minutes=2)),
            "101",
            "102",
            "100",
            "101.5",
            "2.0",
        ],
        [_epoch_ms(START), "100", "101", "99", "100.5", "1.25"],
    ]
    connection = FakeConnection(response(rows))
    page = await provider(connection).fetch_window(INSTRUMENT_ID, TimeFrame.M5, START, END)

    assert connection.sent == [
        {
            "action": "getCandles",
            "requestId": 1,
            "market": "BTC-EUR",
            "interval": "5m",
            "limit": 1440,
            "start": _epoch_ms(START) - 1,
            "end": _epoch_ms(END) - 1,
        }
    ]
    assert [item.open_time for item in page.candles] == sorted(
        item.open_time for item in page.candles if item.open_time is not None
    )
    assert all(isinstance(item.open, Decimal) for item in page.candles)
    assert connection.closed


@pytest.mark.parametrize(
    ("timeframe", "interval"),
    [
        (TimeFrame.M1, "1m"),
        (TimeFrame.M5, "5m"),
        (TimeFrame.M15, "15m"),
        (TimeFrame.M30, "30m"),
        (TimeFrame.H1, "1h"),
        (TimeFrame.H4, "4h"),
        (TimeFrame.D1, "1d"),
    ],
)
async def test_all_application_timeframes_map_one_to_one(
    timeframe: TimeFrame, interval: str
) -> None:
    start = timeframe.interval_start(START)
    end = start + timeframe.duration
    connection = FakeConnection(response([]))
    await provider(connection).fetch_window(INSTRUMENT_ID, timeframe, start, end)

    assert connection.sent[0]["interval"] == interval


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"action": "getCandles", "requestId": 1, "response": {}}, "invalid_response"),
        ({"action": "getCandles", "requestId": 1, "response": [[1, "1", "1"]]}, "invalid_response"),
        (
            {"action": "getCandles", "requestId": 1, "response": [], "market": "ETH-EUR"},
            "invalid_response",
        ),
        (
            {"action": "getCandles", "requestId": 1, "response": [], "interval": "2h"},
            "invalid_response",
        ),
    ],
)
async def test_invalid_response_shapes_market_and_interval_fail_closed(
    payload: dict[str, object], code: str
) -> None:
    connection = FakeConnection(payload)
    with pytest.raises(BackfillProviderError) as error:
        await provider(connection).fetch_window(INSTRUMENT_ID, TimeFrame.M5, START, END)
    assert error.value.code == code
    assert connection.closed


async def test_rate_limit_and_rejected_interval_have_fixed_codes() -> None:
    for payload, expected in (
        ({"action": "getCandles", "requestId": 1, "errorCode": 105}, "rate_limited"),
        (
            {
                "action": "getCandles",
                "requestId": 1,
                "errorCode": 200,
                "error": "Unsupported interval",
            },
            "interval_rejected",
        ),
    ):
        connection = FakeConnection(payload)
        with pytest.raises(BackfillProviderError) as error:
            await provider(connection).fetch_window(INSTRUMENT_ID, TimeFrame.M5, START, END)
        assert error.value.code == expected
        assert connection.closed


async def test_timeout_and_connection_failure_are_classified() -> None:
    hanging = FakeConnection()
    with pytest.raises(BackfillProviderError, match="timeout") as error:
        await provider(hanging).fetch_window(INSTRUMENT_ID, TimeFrame.M5, START, END)
    assert error.value.code == "timeout"
    assert hanging.closed

    with pytest.raises(BackfillProviderError) as error:
        await provider(TransportError("private transport detail")).fetch_window(
            INSTRUMENT_ID, TimeFrame.M5, START, END
        )
    assert error.value.code == "connection_failed"


def _epoch_ms(value: datetime) -> int:
    delta = value - datetime(1970, 1, 1, tzinfo=UTC)
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000
