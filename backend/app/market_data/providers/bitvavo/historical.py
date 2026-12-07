"""Bitvavo historical candles normalized to provider-independent records.

The user consulted the official docs on 2026-12-07:
https://docs.bitvavo.com/docs/websocket-api/get-candlestick-data/
https://docs.bitvavo.com/docs/rest-api/
The WebSocket reference documents descending candle order, a 1440 limit, weight 1, epoch-ms
interval-start timestamps, string OHLCV values, and gaps when no trades occur. The REST
reference lists supported interval codes; their WebSocket equivalence is not independently
confirmed. Direct documentation requests returned HTTP 403. Start/end inclusivity and
inclusion of the current open candle remain unknown; callers use offset request bounds and
always filter the returned timestamps themselves.
"""

import asyncio
import itertools
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy.exc import SQLAlchemyError

from app.domain.market import InstrumentId, TimeFrame
from app.market_data.candles.backfill import (
    BackfillProviderError,
    BackfillStoreUnavailable,
    HistoricalCandle,
    HistoricalCandlePage,
)
from app.market_data.instrument_resolver import ProviderMappingLookup
from app.market_data.providers.bitvavo.mapping import SOURCE
from app.market_data.transport import (
    TransportError,
    TransportRateLimitedError,
    WebSocketConnection,
    WebSocketTransport,
)

_ACTION = "getCandles"
_MAX_UNRELATED_MESSAGES = 100
_MAX_CANDLES = 1440
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_INTERVALS = {timeframe.value: timeframe.value for timeframe in TimeFrame}


class BitvavoHistoricalCandleProvider:
    def __init__(
        self,
        *,
        url: str,
        transport: WebSocketTransport,
        mappings: ProviderMappingLookup,
        connect_timeout: float,
        response_timeout: float,
    ) -> None:
        if connect_timeout <= 0 or response_timeout <= 0:
            raise ValueError("timeouts must be positive")
        self._url = url
        self._transport = transport
        self._mappings = mappings
        self._connect_timeout = connect_timeout
        self._response_timeout = response_timeout
        self._request_ids = itertools.count(1)
        self._cleanups: set[asyncio.Task[None]] = set()

    async def fetch_window(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
        /,
    ) -> HistoricalCandlePage:
        if timeframe.value not in _INTERVALS:
            raise BackfillProviderError("interval_rejected")
        if (
            window_start.utcoffset() is None
            or window_end.utcoffset() is None
            or timeframe.interval_start(window_start) != window_start.astimezone(UTC)
            or timeframe.interval_start(window_end) != window_end.astimezone(UTC)
            or window_start >= window_end
        ):
            raise BackfillProviderError("invalid_response")
        try:
            mapping = await self._mappings.get_mapping(instrument_id, SOURCE)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None
        if (
            mapping is None
            or mapping.instrument_id != instrument_id
            or mapping.source != SOURCE
        ):
            raise BackfillProviderError("invalid_response")
        request_id = next(self._request_ids)
        request = {
            "action": _ACTION,
            "requestId": request_id,
            "market": mapping.external_id,
            "interval": _INTERVALS[timeframe.value],
            "limit": _MAX_CANDLES,
            # Offset both boundaries so inclusive/exclusive server semantics cannot
            # include a candle whose open timestamp is exactly on either window edge.
            "start": _epoch_milliseconds(window_start - timedelta(milliseconds=1)),
            "end": _epoch_milliseconds(window_end - timedelta(milliseconds=1)),
        }
        try:
            connection = await self._connect()
        except TransportRateLimitedError:
            raise BackfillProviderError("rate_limited") from None
        except TransportError:
            raise BackfillProviderError("connection_failed") from None
        except TimeoutError:
            raise BackfillProviderError("timeout") from None
        try:
            async with asyncio.timeout(self._response_timeout):
                await connection.send(json.dumps(request))
                raw = await self._await_response(connection, request_id, mapping.external_id, timeframe)
            return HistoricalCandlePage(
                tuple(sorted(_parse_response(raw), key=_sort_key))
            )
        except TimeoutError:
            raise BackfillProviderError("timeout") from None
        except TransportError:
            raise BackfillProviderError("connection_failed") from None
        finally:
            with suppress(Exception):
                await connection.close()

    async def _connect(self) -> WebSocketConnection:
        task = asyncio.create_task(self._transport.connect(self._url))
        try:
            done, _ = await asyncio.wait({task}, timeout=self._connect_timeout)
        except asyncio.CancelledError:
            await self._abandon_connect(task)
            raise
        if not done:
            await self._abandon_connect(task)
            raise TimeoutError
        if task.cancelled():
            raise TransportError("connection cancelled")
        return task.result()

    async def _abandon_connect(self, task: asyncio.Task[WebSocketConnection]) -> None:
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=self._connect_timeout)
        except asyncio.CancelledError:
            self._close_when_connected(task)
            raise
        if not task.done():
            self._close_when_connected(task)
            return
        if task.cancelled() or task.exception() is not None:
            return
        await _close_quietly(task.result())

    def _close_when_connected(self, task: asyncio.Task[WebSocketConnection]) -> None:
        task.add_done_callback(self._schedule_close)

    def _schedule_close(self, task: asyncio.Task[WebSocketConnection]) -> None:
        if task.cancelled() or task.exception() is not None:
            return
        cleanup = asyncio.get_running_loop().create_task(_close_quietly(task.result()))
        self._cleanups.add(cleanup)
        cleanup.add_done_callback(self._cleanups.discard)

    @staticmethod
    async def _await_response(
        connection: WebSocketConnection,
        request_id: int,
        market: str,
        timeframe: TimeFrame,
    ) -> object:
        for _ in range(_MAX_UNRELATED_MESSAGES):
            try:
                raw: object = json.loads(await connection.receive(), parse_float=Decimal)
            except (json.JSONDecodeError, RecursionError):
                raise BackfillProviderError("invalid_response") from None
            if not isinstance(raw, dict):
                raise BackfillProviderError("invalid_response")
            response_id = raw.get("requestId")
            ours = isinstance(response_id, int) and not isinstance(response_id, bool)
            ours = ours and response_id == request_id
            if "errorCode" in raw and (ours or response_id is None):
                code = raw["errorCode"]
                if isinstance(code, int) and not isinstance(code, bool) and code == 105:
                    raise BackfillProviderError("rate_limited")
                message = raw.get("error")
                if isinstance(message, str) and "interval" in message.casefold():
                    raise BackfillProviderError("interval_rejected")
                raise BackfillProviderError("invalid_response")
            if not ours:
                continue
            if raw.get("action") != _ACTION:
                raise BackfillProviderError("invalid_response")
            if "market" in raw and raw["market"] != market:
                raise BackfillProviderError("invalid_response")
            if "interval" in raw and raw["interval"] != timeframe.value:
                raise BackfillProviderError("invalid_response")
            if "response" not in raw:
                raise BackfillProviderError("invalid_response")
            return raw["response"]
        raise BackfillProviderError("invalid_response")


def _epoch_milliseconds(value: datetime) -> int:
    utc = value.astimezone(UTC)
    elapsed = utc - _EPOCH
    return elapsed.days * 86_400_000 + elapsed.seconds * 1000 + elapsed.microseconds // 1000


async def _close_quietly(connection: WebSocketConnection) -> None:
    with suppress(Exception):
        await connection.close()


def _parse_decimal(value: object) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _parse_response(response: object) -> list[HistoricalCandle]:
    if not isinstance(response, list):
        raise BackfillProviderError("invalid_response")
    candles: list[HistoricalCandle] = []
    for row in response:
        if not isinstance(row, list) or len(row) != 6:
            raise BackfillProviderError("invalid_response")
        timestamp = row[0]
        open_time: datetime | None = None
        if isinstance(timestamp, int) and not isinstance(timestamp, bool):
            try:
                open_time = _EPOCH + timedelta(milliseconds=timestamp)
            except OverflowError:
                open_time = None
        candles.append(
            HistoricalCandle(
                open_time=open_time,
                open=_parse_decimal(row[1]),
                high=_parse_decimal(row[2]),
                low=_parse_decimal(row[3]),
                close=_parse_decimal(row[4]),
                volume=_parse_decimal(row[5]),
            )
        )
    return candles


def _sort_key(candle: HistoricalCandle) -> tuple[bool, datetime]:
    return (candle.open_time is None, candle.open_time or datetime.max.replace(tzinfo=UTC))
