"""Bitvavo order writer (TASK-025D2): one fixed ``POST /v2/order`` with two fixed bodies.

It can place only a FOK limit buy and a standalone ``stopLoss`` sell without ``codGroupId``
(TASK-025D0, B-02). There is no generic request, amend, cancel, market order or retry: every
call sends at most one request. The result is classified strictly (B-12):

* ``accepted``: HTTP 200 whose JSON confirms the market, client order ID, side and order type,
  with a well-formed ``orderId``.
* ``rejected``: an error response with an integer ``errorCode``. Whether it is definitive is
  decided by ``SubmitResult.definitively_rejected``; only HTTP 400 with 205 or 216 is.
* ``unknown``: everything else, including timeouts, transport errors, redirects, unreadable or
  ambiguous bodies and a 200 that does not confirm the identity of this order.

Credentials, the signature and the signed headers never appear in logs, exceptions or ``repr``.
Use an API key with trade permission only; never one with withdrawal permission.
"""

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Context, Decimal
from types import TracebackType
from typing import Final, Self
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.live_trading.bitvavo.client import BASE_URL, MAX_WINDOW_MS
from app.live_trading.bitvavo.mapping import decode_json
from app.live_trading.exchange import (
    EntryPlacement,
    StopPlacement,
    SubmitOutcome,
    SubmitResult,
)
from app.live_trading.models import TriggerReference

ORDER_PATH: Final = "/v2/order"
TRIGGER_REFERENCES: Final = {
    TriggerReference.LAST_TRADE: "lastTrade",
    TriggerReference.BEST_BID: "bestBid",
    TriggerReference.BEST_ASK: "bestAsk",
    TriggerReference.MID_PRICE: "midPrice",
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ORDER_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
logger = logging.getLogger(__name__)


def _epoch_ms(value: datetime) -> int:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("the clock must return timezone-aware datetimes")
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def plain_decimal(value: Decimal) -> str:
    """A positional decimal string without exponent or trailing zeros. Never rounds."""
    # A wide context: the ambient precision (28 digits by default) must never round.
    text = format(value.normalize(Context(prec=160)), "f")
    if Decimal(text) != value:
        raise ValueError("decimal cannot be represented exactly")
    return text


def entry_body(placement: EntryPlacement) -> dict[str, object]:
    """The only entry body: a FOK limit buy. Key order is fixed."""
    return {
        "market": placement.market,
        "side": "buy",
        "orderType": "limit",
        "amount": plain_decimal(placement.amount),
        "price": plain_decimal(placement.limit_price),
        "timeInForce": "FOK",
        "clientOrderId": str(placement.client_order_id),
        "operatorId": placement.operator_id,
    }


def stop_body(placement: StopPlacement) -> dict[str, object]:
    """The only stop body: a standalone stopLoss sell, deliberately without ``codGroupId``."""
    return {
        "market": placement.market,
        "side": "sell",
        "orderType": "stopLoss",
        "amount": plain_decimal(placement.amount),
        "triggerType": "price",
        "triggerAmount": plain_decimal(placement.trigger_price),
        "triggerReference": TRIGGER_REFERENCES[placement.trigger_reference],
        "clientOrderId": str(placement.client_order_id),
        "operatorId": placement.operator_id,
    }


def encode_body(body: dict[str, object]) -> bytes:
    """The exact bytes that are both signed and sent."""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class BitvavoOrderWriter:
    """``ExchangeOrderWriter`` for Bitvavo. Not wired to any runtime (025E)."""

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
        # httpx never retries a request by itself; redirects are not followed.
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"BitvavoOrderWriter(window_ms={self._window_ms})"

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

    async def place_fok_entry(self, placement: EntryPlacement) -> SubmitResult:
        return await self._place(entry_body(placement), placement.client_order_id)

    async def place_protective_stop(self, placement: StopPlacement) -> SubmitResult:
        return await self._place(stop_body(placement), placement.client_order_id)

    def _signature(self, timestamp: int, body: bytes) -> str:
        message = f"{timestamp}POST{ORDER_PATH}".encode("ascii") + body
        return hmac.new(
            self._secret.get_secret_value().encode("ascii"), message, hashlib.sha256
        ).hexdigest()

    async def _place(self, body: dict[str, object], client_order_id: UUID) -> SubmitResult:
        content = encode_body(body)
        timestamp = _epoch_ms(self._clock())
        headers = {
            "Bitvavo-Access-Key": self._key.get_secret_value(),
            "Bitvavo-Access-Signature": self._signature(timestamp, content),
            "Bitvavo-Access-Timestamp": str(timestamp),
            "Bitvavo-Access-Window": str(self._window_ms),
            "Content-Type": "application/json",
        }
        market = str(body["market"])
        try:
            response = await self._client.post(ORDER_PATH, content=content, headers=headers)
        except httpx.HTTPError as error:
            # The request may have reached the exchange: unknown, never retried.
            logger.error(
                "bitvavo place order outcome unknown",
                extra={
                    "market": market,
                    "client_order_id": str(client_order_id),
                    "error_type": type(error).__name__,
                },
            )
            return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
        result = classify_response(response, body)
        logger.info(
            "bitvavo place order %s",
            result.outcome.value,
            extra={
                "market": market,
                "client_order_id": str(client_order_id),
                "http_status": response.status_code,
                "error_code": result.error_code,
            },
        )
        return result


def classify_response(response: httpx.Response, body: dict[str, object]) -> SubmitResult:
    """Classify one Create order response for the request ``body`` (B-12)."""
    status = response.status_code
    try:
        payload = decode_json(response.content)
    except ValueError, RecursionError:
        payload = None
    if not isinstance(payload, dict):
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    if status != 200:
        code = payload.get("errorCode")
        if 400 <= status < 600 and type(code) is int:
            return SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=status, error_code=code)
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    if "errorCode" in payload:
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    order_id = payload.get("orderId")
    if not (isinstance(order_id, str) and _ORDER_ID.fullmatch(order_id)):
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    for field in ("market", "side", "orderType", "clientOrderId"):
        if payload.get(field) != body[field]:
            return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    if "operatorId" in payload and payload["operatorId"] != body["operatorId"]:
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    if (
        "timeInForce" in body
        and payload.get("timeInForce", body["timeInForce"]) != (body["timeInForce"])
    ):
        return SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    return SubmitResult(outcome=SubmitOutcome.ACCEPTED, exchange_order_id=order_id)
