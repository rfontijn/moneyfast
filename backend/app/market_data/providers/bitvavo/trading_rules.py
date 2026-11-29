"""Bitvavo public market rules, normalized into provider-independent ``TradingRules``.

Source: the public WebSocket action ``getMarkets``
(https://docs.bitvavo.com/docs/websocket-api/get-markets/, consulted 2026-11-29). No
credentials, account data or orders are involved. Field mapping:

* ``tickSize`` -> ``price_step``. Bitvavo validates that a price is a multiple of the tick
  size (https://docs.bitvavo.com/releases/v2.12.0/), so it is a fixed step.
* ``quantityDecimals`` (n) -> ``quantity_step`` = 10^-n. An amount may have at most n
  decimals, which is exactly "a whole multiple of 10^-n".
* ``minOrderInBaseAsset`` -> ``minimum_base_quantity`` and ``minOrderInQuoteAsset`` ->
  ``minimum_quote_notional``.
* ``status``: ``trading`` -> open, ``halted`` -> closed; ``auction``, ``auctionMatching``
  and any other value -> unknown.
* ``pricePrecision`` is deprecated (significant digits, now always ``null``) and ignored;
  so are maximums, ``notionalDecimals``, ``orderTypes`` and ``feeCategory``.

A missing or ``null`` field stays ``None``; a present field that is malformed, zero or
negative makes the whole response invalid. ``observed_at`` is read after the response was
received; it does not prove that the rules were valid earlier or are still valid.
"""

import asyncio
import itertools
import json
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StrictStr,
    ValidationError,
)

from app.domain.market import InstrumentId, MarketStatus, TradingRules
from app.market_data.instrument_resolver import ProviderMappingLookup
from app.market_data.providers.bitvavo.mapping import SOURCE
from app.market_data.providers.bitvavo.messages import BitvavoDecimal
from app.market_data.trading_rules import TradingRulesUnavailableError
from app.market_data.transport import (
    TransportError,
    TransportRateLimitedError,
    WebSocketConnection,
    WebSocketTransport,
)

logger = logging.getLogger(__name__)

_ACTION = "getMarkets"
_RATE_LIMIT_ERROR_CODE = 105
_MAX_QUANTITY_DECIMALS = 40
_MAX_UNRELATED_MESSAGES = 100
_MAX_ERROR_TEXT = 200
_STATUSES = {"trading": MarketStatus.OPEN, "halted": MarketStatus.CLOSED}


def _require_positive(value: Decimal) -> Decimal:
    if value <= 0:
        raise ValueError("expected a positive number")
    return value


def _parse_quantity_decimals(value: object) -> int:
    # The docs show both an integer and a digit string; both are exact.
    if isinstance(value, int) and not isinstance(value, bool):
        count = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 2:
        count = int(value)
    else:
        raise ValueError("expected a non-negative integer")
    if not 0 <= count <= _MAX_QUANTITY_DECIMALS:
        raise ValueError("number of decimals out of range")
    return count


PositiveBitvavoDecimal = Annotated[BitvavoDecimal, AfterValidator(_require_positive)]
QuantityDecimals = Annotated[int, BeforeValidator(_parse_quantity_decimals)]


class _MarketWire(BaseModel):
    """One ``getMarkets`` entry; must never leave this module."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    market: StrictStr
    status: StrictStr | None = None
    tickSize: PositiveBitvavoDecimal | None = None  # noqa: N815 - wire field name
    quantityDecimals: QuantityDecimals | None = None  # noqa: N815
    minOrderInBaseAsset: PositiveBitvavoDecimal | None = None  # noqa: N815
    minOrderInQuoteAsset: PositiveBitvavoDecimal | None = None  # noqa: N815


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _step_for_decimals(count: int) -> Decimal:
    # Built from a tuple: exact and independent of the global Decimal context.
    return Decimal((0, (1,), -count))


def _status(value: str | None) -> MarketStatus:
    if value is None:
        return MarketStatus.UNKNOWN
    return _STATUSES.get(value, MarketStatus.UNKNOWN)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


async def _close_quietly(connection: WebSocketConnection) -> None:
    with suppress(Exception):
        await connection.close()


class BitvavoTradingRulesProvider:
    """Fetches current public market rules per instrument on request.

    Every call opens its own connection, sends one ``getMarkets`` request and closes the
    connection, also on errors and cancellation. There is no cache, no background task
    and no stale fallback: every failure raises ``TradingRulesUnavailableError``.
    """

    def __init__(
        self,
        *,
        url: str,
        transport: WebSocketTransport,
        mappings: ProviderMappingLookup,
        connect_timeout: float,
        response_timeout: float,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not connect_timeout > 0 or not response_timeout > 0:
            raise ValueError("timeouts must be positive")
        self._url = url
        self._transport = transport
        self._mappings = mappings
        self._connect_timeout = connect_timeout
        self._response_timeout = response_timeout
        self._clock = clock
        self._request_ids = itertools.count(1)
        # Strong references to pending closes of abandoned late connections.
        self._cleanups: set[asyncio.Task[None]] = set()

    @property
    def source(self) -> str:
        return SOURCE

    async def get_trading_rules(self, instrument_id: InstrumentId) -> TradingRules:
        market: str | None = None
        try:
            market = await self._external_id(instrument_id)
            response = await self._fetch(market)
            observed_at = self._clock()
            return self._normalize(instrument_id, market, response, observed_at)
        except TradingRulesUnavailableError as exc:
            logger.warning(
                "Trading rules unavailable",
                extra={
                    "event": "trading_rules.unavailable",
                    "provider": SOURCE,
                    "market": market,
                    "reason": str(exc),
                },
            )
            raise

    async def _external_id(self, instrument_id: InstrumentId) -> str:
        try:
            mapping = await self._mappings.get_mapping(instrument_id, SOURCE)
        except Exception as exc:
            raise TradingRulesUnavailableError(
                f"instrument mapping lookup failed: {type(exc).__name__}"
            ) from None
        if mapping is None:
            raise TradingRulesUnavailableError("no bitvavo mapping for instrument")
        if mapping.instrument_id != instrument_id or mapping.source != SOURCE:
            raise TradingRulesUnavailableError("instrument mapping does not match the request")
        return mapping.external_id

    async def _fetch(self, market: str) -> object:
        request_id = next(self._request_ids)
        try:
            connection = await self._connect()
        except TransportRateLimitedError:
            raise TradingRulesUnavailableError("rate limited") from None
        except TransportError as exc:
            raise TradingRulesUnavailableError(f"connection failed: {exc}") from None
        except TimeoutError:
            raise TradingRulesUnavailableError("connect timed out") from None
        try:
            async with asyncio.timeout(self._response_timeout):
                await connection.send(
                    json.dumps({"action": _ACTION, "requestId": request_id, "market": market})
                )
                return await self._await_response(connection, request_id)
        except TransportError:
            raise TradingRulesUnavailableError("connection lost") from None
        except TimeoutError:
            raise TradingRulesUnavailableError("response timed out") from None
        finally:
            with suppress(Exception):
                await connection.close()

    async def _connect(self) -> WebSocketConnection:
        # The connect runs as its own task so that a connection completing right after a
        # timeout or cancellation is still observed and closed instead of leaking.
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
            raise TradingRulesUnavailableError("connect was cancelled by the transport")
        return task.result()

    async def _abandon_connect(self, task: asyncio.Task[WebSocketConnection]) -> None:
        task.cancel()
        try:
            # Bounded grace period: a transport that ignores cancellation cannot block us.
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
        # Whenever the abandoned connect still succeeds later, close that connection.
        task.add_done_callback(self._schedule_close)

    def _schedule_close(self, task: asyncio.Task[WebSocketConnection]) -> None:
        if task.cancelled() or task.exception() is not None:
            return
        cleanup = asyncio.get_running_loop().create_task(_close_quietly(task.result()))
        self._cleanups.add(cleanup)
        cleanup.add_done_callback(self._cleanups.discard)

    async def _await_response(self, connection: WebSocketConnection, request_id: int) -> object:
        for _ in range(_MAX_UNRELATED_MESSAGES):
            text = await connection.receive()
            try:
                raw = json.loads(text, parse_float=Decimal)
            except json.JSONDecodeError, RecursionError:
                raise TradingRulesUnavailableError("malformed response") from None
            if not isinstance(raw, dict):
                raise TradingRulesUnavailableError("response is not a JSON object")
            raw_request_id = raw.get("requestId")
            ours = _is_int(raw_request_id) and raw_request_id == request_id
            if "errorCode" in raw and (ours or raw_request_id is None):
                raise self._error(raw)
            if ours and raw.get("action") == _ACTION:
                if "response" not in raw:
                    raise TradingRulesUnavailableError("response without market data")
                return raw["response"]
        raise TradingRulesUnavailableError("no response among unrelated messages")

    @staticmethod
    def _error(raw: dict[str, Any]) -> TradingRulesUnavailableError:
        code = raw.get("errorCode")
        if not _is_int(code):
            return TradingRulesUnavailableError("error response with an invalid errorCode")
        if code == _RATE_LIMIT_ERROR_CODE:
            return TradingRulesUnavailableError("rate limited (errorCode 105)")
        return TradingRulesUnavailableError(f"bitvavo error response (errorCode {code})")

    @staticmethod
    def _normalize(
        instrument_id: InstrumentId, market: str, response: object, observed_at: datetime
    ) -> TradingRules:
        entries = response if isinstance(response, list) else [response]
        if not entries:
            raise TradingRulesUnavailableError("empty market data")
        parsed: list[_MarketWire] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise TradingRulesUnavailableError("market data is not a JSON object")
            try:
                parsed.append(_MarketWire.model_validate(entry))
            except ValidationError as exc:
                # Report only field locations; never the offending input values.
                fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
                raise TradingRulesUnavailableError(
                    "invalid market data: " + ", ".join(fields)[:_MAX_ERROR_TEXT]
                ) from None
        if any(entry.market != market for entry in parsed):
            raise TradingRulesUnavailableError("response contains a different market")
        first = parsed[0]
        if any(entry != first for entry in parsed[1:]):
            raise TradingRulesUnavailableError("conflicting duplicate market data")
        decimals = first.quantityDecimals
        try:
            return TradingRules(
                instrument_id=instrument_id,
                source=SOURCE,
                observed_at=observed_at,
                market_status=_status(first.status),
                price_step=first.tickSize,
                quantity_step=None if decimals is None else _step_for_decimals(decimals),
                minimum_base_quantity=first.minOrderInBaseAsset,
                minimum_quote_notional=first.minOrderInQuoteAsset,
            )
        except ValidationError:
            raise TradingRulesUnavailableError("normalized trading rules are invalid") from None
