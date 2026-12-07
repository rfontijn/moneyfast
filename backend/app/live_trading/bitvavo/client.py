"""Read-only Bitvavo client: it can only sign and send ``GET /v2/order``.

There is deliberately no generic request method. Credentials, the signature and the signed
headers never appear in logs, exception text or ``repr``.
"""

import hashlib
import hmac
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.live_trading.bitvavo.mapping import decode_json, map_order
from app.live_trading.exchange import ExchangeOrderRead, PayloadDefect, ReadOutcome

BASE_URL = "https://api.bitvavo.com"
ORDER_PATH = "/v2/order"
MAX_WINDOW_MS = 10_000
# Bitvavo errors page: "240 - The order does not exist or is no longer active".
ORDER_NOT_FOUND_ERROR_CODE = 240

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


class BitvavoOrderReader:
    """ExchangeOrderReader for Bitvavo's Get order endpoint."""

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

    def _signature(self, timestamp: int, query: str) -> str:
        message = f"{timestamp}GET{ORDER_PATH}?{query}"
        return hmac.new(
            self._secret.get_secret_value().encode("ascii"),
            message.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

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
        timestamp = _epoch_ms(self._clock())
        headers = {
            "Bitvavo-Access-Key": self._key.get_secret_value(),
            "Bitvavo-Access-Signature": self._signature(timestamp, query),
            "Bitvavo-Access-Timestamp": str(timestamp),
            "Bitvavo-Access-Window": str(self._window_ms),
        }
        try:
            response = await self._client.get(f"{ORDER_PATH}?{query}", headers=headers)
        except httpx.HTTPError as error:
            # Log only the error type: exception text is not needed and never trusted.
            logger.warning(
                "bitvavo get order unavailable",
                extra={"market": market, "error_type": type(error).__name__},
            )
            return ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        result = self._interpret(
            response,
            market=market,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
        logger.info(
            "bitvavo get order %s",
            result.outcome.value,
            extra={"market": market, "http_status": response.status_code},
        )
        return result

    @staticmethod
    def _interpret(
        response: httpx.Response,
        *,
        market: str,
        exchange_order_id: str | None,
        client_order_id: UUID | None,
    ) -> ExchangeOrderRead:
        status = response.status_code
        if status == 429:
            return ExchangeOrderRead(outcome=ReadOutcome.RATE_LIMITED)
        if status >= 500 or status < 200 or 300 <= status < 400:
            return ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        try:
            payload = decode_json(response.content)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and "errorCode" in payload:
            code = payload["errorCode"]
            if type(code) is int and code == ORDER_NOT_FOUND_ERROR_CODE:
                return ExchangeOrderRead(outcome=ReadOutcome.NOT_FOUND)
            return ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        if status != 200:
            return ExchangeOrderRead(outcome=ReadOutcome.UNAVAILABLE)
        if payload is None:
            return ExchangeOrderRead(
                outcome=ReadOutcome.INVALID_PAYLOAD, defect=PayloadDefect.IDENTITY
            )
        return map_order(
            payload,
            market=market,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
