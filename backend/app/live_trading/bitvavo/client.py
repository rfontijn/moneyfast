"""Read-only Bitvavo client: it can only sign and send three fixed GET requests.

``GET /v2/order``, ``GET /v2/orders`` and ``GET /v2/trades``. There is deliberately no generic
request method: the path is never caller-controlled. Credentials, the signature and the signed
headers never appear in logs, exception text or ``repr``.
"""

import hashlib
import hmac
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Final, Literal, Self
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.live_trading.bitvavo.mapping import (
    decode_json,
    map_order,
    map_order_page,
    map_trade_page,
)
from app.live_trading.exchange import (
    ExchangeOrderPage,
    ExchangeOrderRead,
    ExchangeTradePage,
    PayloadDefect,
    ReadOutcome,
)

BASE_URL = "https://api.bitvavo.com"
ORDER_PATH: Final = "/v2/order"
ORDERS_PATH: Final = "/v2/orders"
TRADES_PATH: Final = "/v2/trades"
MAX_WINDOW_MS = 10_000
MAX_LIMIT = 1000
# Bitvavo Get trade history: the time window between start and end is at most 24 hours.
MAX_TRADE_WINDOW_MS = 86_400_000
# Bitvavo errors page: "240 - The order does not exist or is no longer active".
ORDER_NOT_FOUND_ERROR_CODE = 240

_Path = Literal["/v2/order", "/v2/orders", "/v2/trades"]
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Query values are restricted so that the signed query is byte-identical to the sent one.
_MARKET = re.compile(r"^[A-Z0-9]{1,20}-EUR$")
_ORDER_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
logger = logging.getLogger(__name__)


def _epoch_ms(value: datetime) -> int:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("the clock must return timezone-aware datetimes")
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _bound_ms(value: datetime) -> int:
    """Convert a time bound exactly: whole milliseconds after the epoch, never rounded."""
    milliseconds = _epoch_ms(value)
    if value.microsecond % 1000 or milliseconds <= 0:
        raise ValueError("time bounds must be positive whole epoch milliseconds")
    return milliseconds


def order_query(market: str, *, exchange_order_id: str | None, client_order_id: UUID | None) -> str:
    """Return the query in its fixed signed order: market, then exactly one order ID."""
    if not _MARKET.fullmatch(market):
        raise ValueError("invalid market")
    if (exchange_order_id is None) == (client_order_id is None):
        raise ValueError("expected exactly one of exchange_order_id and client_order_id")
    if exchange_order_id is not None:
        if not _ORDER_ID.fullmatch(exchange_order_id):
            raise ValueError("invalid exchange order ID")
        return f"market={market}&orderId={exchange_order_id}"
    return f"market={market}&clientOrderId={client_order_id}"


def list_query(market: str, *, limit: int, start: datetime | None, end: datetime | None) -> str:
    """Return the query in its fixed signed order: market, limit, start, end.

    No ID cursors (``orderIdFrom/To``, ``tradeIdFrom/To``) and never the deprecated ``tradeId``.
    """
    if not _MARKET.fullmatch(market):
        raise ValueError("invalid market")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    start_ms = None if start is None else _bound_ms(start)
    end_ms = None if end is None else _bound_ms(end)
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        raise ValueError("start must not be after end")
    parts = [f"market={market}", f"limit={limit}"]
    if start_ms is not None:
        parts.append(f"start={start_ms}")
    if end_ms is not None:
        parts.append(f"end={end_ms}")
    return "&".join(parts)


def trades_query(market: str, *, limit: int, start: datetime, end: datetime) -> str:
    """Trade history query: both bounds are required and span at most 24 hours."""
    query = list_query(market, limit=limit, start=start, end=end)
    if _bound_ms(end) - _bound_ms(start) > MAX_TRADE_WINDOW_MS:
        raise ValueError("a trade history window spans at most 24 hours")
    return query


class BitvavoOrderReader:
    """ExchangeOrderReader and ExchangeHistoryReader for Bitvavo's read-only order endpoints."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        api_secret: SecretStr,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        window_ms: int = MAX_WINDOW_MS,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not all(
            value and value.isascii() and value.isprintable()
            for value in (api_key.get_secret_value(), api_secret.get_secret_value())
        ):
            raise ValueError("Bitvavo API credentials must be non-empty printable ASCII")
        if isinstance(window_ms, bool) or not 1 <= window_ms <= MAX_WINDOW_MS:
            raise ValueError(f"window_ms must be between 1 and {MAX_WINDOW_MS}")
        if not timeout_seconds > 0:
            raise ValueError("timeout_seconds must be positive")
        self._key = api_key
        self._secret = api_secret
        self._clock = clock
        self._window_ms = window_ms
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"BitvavoOrderReader(window_ms={self._window_ms})"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _signature(self, timestamp: int, path: _Path, query: str) -> str:
        message = f"{timestamp}GET{path}?{query}"
        return hmac.new(
            self._secret.get_secret_value().encode("ascii"),
            message.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    async def _send(
        self, path: _Path, query: str, *, operation: str, market: str
    ) -> httpx.Response | None:
        """Sign and send one fixed GET request. ``None`` means the exchange was unreachable."""
        timestamp = _epoch_ms(self._clock())
        headers = {
            "Bitvavo-Access-Key": self._key.get_secret_value(),
            "Bitvavo-Access-Signature": self._signature(timestamp, path, query),
            "Bitvavo-Access-Timestamp": str(timestamp),
            "Bitvavo-Access-Window": str(self._window_ms),
        }
        try:
            return await self._client.get(f"{path}?{query}", headers=headers)
        except httpx.HTTPError as error:
            # Log only the error type: exception text is not needed and never trusted.
            logger.warning(
                "bitvavo %s unavailable",
                operation,
                extra={"market": market, "error_type": type(error).__name__},
            )
            return None

    @staticmethod
    def _log(operation: str, market: str, outcome: ReadOutcome, response: httpx.Response) -> None:
        logger.info(
            "bitvavo %s %s",
            operation,
            outcome.value,
            extra={"market": market, "http_status": response.status_code},
        )

    async def get_order(
        self,
        market: str,
        *,
        exchange_order_id: str | None = None,
        client_order_id: UUID | None = None,
    ) -> ExchangeOrderRead:
        query = order_query(
            market, exchange_order_id=exchange_order_id, client_order_id=client_order_id
        )
        response = await self._send(ORDER_PATH, query, operation="get order", market=market)
        if response is None:
            return ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        result = self._interpret(
            response,
            market=market,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
        self._log("get order", market, result.outcome, response)
        return result

    async def get_orders(
        self,
        market: str,
        *,
        limit: int,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> ExchangeOrderPage:
        """Read one page of own orders of one market (``GET /v2/orders``)."""
        query = list_query(market, limit=limit, start=start, end=end)
        response = await self._send(ORDERS_PATH, query, operation="get orders", market=market)
        if response is None:
            return ExchangeOrderPage(outcome=ReadOutcome.UNAVAILABLE)
        outcome, payload = _classify(response)
        if outcome == ReadOutcome.INVALID_PAYLOAD:
            page = ExchangeOrderPage(
                outcome=ReadOutcome.INVALID_PAYLOAD, defect=PayloadDefect.IDENTITY
            )
        elif outcome is not None:
            # "Order not found" has no meaning for a list request.
            page = ExchangeOrderPage(outcome=_list_outcome(outcome))
        else:
            page = map_order_page(payload, market=market)
        self._log("get orders", market, page.outcome, response)
        return page

    async def get_trade_history(
        self, market: str, *, limit: int, start: datetime, end: datetime
    ) -> ExchangeTradePage:
        """Read one page of own trades of one market (``GET /v2/trades``), at most 24 hours."""
        query = trades_query(market, limit=limit, start=start, end=end)
        response = await self._send(TRADES_PATH, query, operation="get trades", market=market)
        if response is None:
            return ExchangeTradePage(outcome=ReadOutcome.UNAVAILABLE)
        outcome, payload = _classify(response)
        if outcome == ReadOutcome.INVALID_PAYLOAD:
            page = ExchangeTradePage(
                outcome=ReadOutcome.INVALID_PAYLOAD, defect=PayloadDefect.IDENTITY
            )
        elif outcome is not None:
            page = ExchangeTradePage(outcome=_list_outcome(outcome))
        else:
            page = map_trade_page(payload, market=market)
        self._log("get trades", market, page.outcome, response)
        return page

    @staticmethod
    def _interpret(
        response: httpx.Response,
        *,
        market: str,
        exchange_order_id: str | None,
        client_order_id: UUID | None,
    ) -> ExchangeOrderRead:
        outcome, payload = _classify(response)
        if outcome == ReadOutcome.INVALID_PAYLOAD:
            return ExchangeOrderRead(
                outcome=ReadOutcome.INVALID_PAYLOAD, defect=PayloadDefect.IDENTITY
            )
        if outcome is not None:
            return ExchangeOrderRead(outcome=outcome)
        return map_order(
            payload,
            market=market,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )


def _list_outcome(outcome: ReadOutcome) -> ReadOutcome:
    return ReadOutcome.UNAVAILABLE if outcome == ReadOutcome.NOT_FOUND else outcome


def _classify(response: httpx.Response) -> tuple[ReadOutcome | None, object]:
    """Return the failure outcome of a response, or ``None`` and its decoded JSON payload."""
    status = response.status_code
    if status == 429:
        return ReadOutcome.RATE_LIMITED, None
    if status >= 500 or status < 200 or 300 <= status < 400:
        return ReadOutcome.UNAVAILABLE, None
    try:
        payload = decode_json(response.content)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and "errorCode" in payload:
        code = payload["errorCode"]
        if type(code) is int and code == ORDER_NOT_FOUND_ERROR_CODE:
            return ReadOutcome.NOT_FOUND, None
        return ReadOutcome.UNAVAILABLE, None
    if status != 200:
        return ReadOutcome.UNAVAILABLE, None
    if payload is None:
        return ReadOutcome.INVALID_PAYLOAD, None
    return None, payload
