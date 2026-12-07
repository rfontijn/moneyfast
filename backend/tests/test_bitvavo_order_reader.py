"""Bitvavo Get order client: signing, read-only surface, mapping and failure outcomes.

Only ``httpx.MockTransport`` is used: no network and never a live account.
"""

import hashlib
import hmac
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from app.live_trading.bitvavo import BitvavoOrderReader
from app.live_trading.bitvavo.client import order_query
from app.live_trading.exchange import ExchangeOrderRead, PayloadDefect, ReadOutcome
from app.live_trading.models import ExchangeStatus, FillSource

KEY = "test-access-key-0001"
SECRET = "test-api-secret-0001"
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
TIMESTAMP = "1796644800000"
ORDER_ID = "95d92d6c-ecf0-4960-a608-9953ef71652e"
CLIENT_ID = UUID("2f1e0d3c-4b5a-4968-8776-655443322110")
FILL_ID = "371c6bd3-d06d-4573-9f15-18697cd210e5"
D = Decimal
Handler = Callable[[httpx.Request], httpx.Response]


def fill_payload(**changes: Any) -> dict[str, Any]:
    fill: dict[str, Any] = {
        "id": FILL_ID,
        "timestamp": 1796644740000,
        "amount": "1",
        "price": "60",
        "taker": True,
        "fee": "0.06",
        "feeCurrency": "EUR",
        "settled": True,
    }
    fill.update(changes)
    return fill


def order_payload(**changes: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "orderId": ORDER_ID,
        "clientOrderId": str(CLIENT_ID),
        "market": "BTC-EUR",
        "created": 1796644700000,
        "updated": 1796644750000,
        "status": "filled",
        "side": "buy",
        "orderType": "limit",
        "amount": "1",
        "amountRemaining": "0",
        "price": "60",
        "onHold": "0",
        "onHoldCurrency": "EUR",
        "filledAmount": "1",
        "filledAmountQuote": "60",
        "feePaid": "0.06",
        "feeCurrency": "EUR",
        "fills": [fill_payload()],
        "selfTradePrevention": "decrementAndCancel",
        "visible": True,
        "timeInForce": "FOK",
        "postOnly": False,
    }
    payload.update(changes)
    return payload


def without(payload: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in payload.items() if name != key}


def reader(handler: Handler) -> BitvavoOrderReader:
    return BitvavoOrderReader(
        api_key=SecretStr(KEY),
        api_secret=SecretStr(SECRET),
        clock=lambda: NOW,
        window_ms=5000,
        transport=httpx.MockTransport(handler),
    )


def respond(body: object, status: int = 200) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return handle


def raw(content: bytes, status: int = 200) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=content)

    return handle


def raising(error: type[httpx.TransportError]) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        raise error("simulated transport failure", request=request)

    return handle


async def read_by_order_id(handler: Handler) -> ExchangeOrderRead:
    async with reader(handler) as client:
        return await client.get_order("BTC-EUR", exchange_order_id=ORDER_ID)


def expected_signature(query: str) -> str:
    # Bitvavo: HMAC-SHA256(secret, timestamp + method + path-with-query + body).
    message = f"{TIMESTAMP}GET/v2/order?{query}"
    return hmac.new(SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup", "query"),
    [
        ({"exchange_order_id": ORDER_ID}, f"market=BTC-EUR&orderId={ORDER_ID}"),
        ({"client_order_id": CLIENT_ID}, f"market=BTC-EUR&clientOrderId={CLIENT_ID}"),
    ],
)
async def test_sends_one_signed_get_order_request(lookup: dict[str, Any], query: str) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=order_payload())

    async with reader(handle) as client:
        result = await client.get_order("BTC-EUR", **lookup)

    assert result.outcome == ReadOutcome.FOUND
    (request,) = requests
    assert request.method == "GET"
    assert (request.url.scheme, request.url.host) == ("https", "api.bitvavo.com")
    assert request.url.raw_path == f"/v2/order?{query}".encode()
    assert request.content == b""
    assert request.headers["Bitvavo-Access-Key"] == KEY
    assert request.headers["Bitvavo-Access-Timestamp"] == TIMESTAMP
    assert request.headers["Bitvavo-Access-Window"] == "5000"
    assert request.headers["Bitvavo-Access-Signature"] == expected_signature(query)


def test_reader_exposes_no_other_request_than_the_fixed_reads() -> None:
    public = {name for name in dir(BitvavoOrderReader) if not name.startswith("_")}
    assert public == {"aclose", "get_order", "get_orders", "get_trade_history"}


@pytest.mark.parametrize(
    ("market", "order_id", "client_id"),
    [
        ("BTC-EUR", ORDER_ID, CLIENT_ID),
        ("BTC-EUR", None, None),
        ("BTC-EUR&orderId=other", ORDER_ID, None),
        ("btc-eur", ORDER_ID, None),
        ("BTC-EUR", "other&market=ETH-EUR", None),
        ("BTC-EUR", "", None),
    ],
)
def test_query_requires_one_safe_order_identity(
    market: str, order_id: str | None, client_id: UUID | None
) -> None:
    with pytest.raises(ValueError):
        order_query(market, exchange_order_id=order_id, client_order_id=client_id)


@pytest.mark.parametrize(
    "changes",
    [
        {"window_ms": 0},
        {"window_ms": 10_001},
        {"window_ms": True},
        {"timeout_seconds": 0},
        {"api_key": SecretStr("")},
        {"api_secret": SecretStr("secret\n")},
    ],
)
def test_constructor_rejects_invalid_settings_without_echoing_secrets(
    changes: dict[str, Any],
) -> None:
    arguments: dict[str, Any] = {"api_key": SecretStr(KEY), "api_secret": SecretStr(SECRET)}
    arguments.update(changes)
    with pytest.raises(ValueError) as error:
        BitvavoOrderReader(**arguments)
    assert KEY not in str(error.value)
    assert SECRET not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler",
    [
        respond(order_payload()),
        respond({"errorCode": 240, "error": "No order found."}, 404),
        respond({"errorCode": 305, "error": "No active API key found."}, 403),
        raw(b"", 500),
        raising(httpx.ConnectError),
        raising(httpx.ReadTimeout),
    ],
)
async def test_credentials_and_signature_never_appear_in_logs_or_repr(
    handler: Handler, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with reader(handler) as client:
        await client.get_order("BTC-EUR", exchange_order_id=ORDER_ID)
        texts = [repr(client), str(client)]
    texts.append(caplog.text)
    texts.extend(str(record.__dict__) for record in caplog.records)
    signature = expected_signature(f"market=BTC-EUR&orderId={ORDER_ID}")
    for text in texts:
        assert KEY not in text
        assert SECRET not in text
        assert signature not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wire", "status"),
    [
        ("new", ExchangeStatus.NEW),
        ("awaitingTrigger", ExchangeStatus.AWAITING_TRIGGER),
        ("partiallyFilled", ExchangeStatus.PARTIALLY_FILLED),
        ("filled", ExchangeStatus.FILLED),
        ("canceled", ExchangeStatus.CANCELED),
        ("expired", ExchangeStatus.EXPIRED),
    ],
)
async def test_every_bitvavo_status_maps(wire: str, status: ExchangeStatus) -> None:
    result = await read_by_order_id(respond(order_payload(status=wire)))
    assert result.order is not None
    assert result.order.status == status


@pytest.mark.asyncio
async def test_found_order_maps_amounts_identity_and_rest_fills() -> None:
    result = await read_by_order_id(respond(order_payload(restatementReason="feeChanged")))
    assert result.outcome == ReadOutcome.FOUND
    order = result.order
    assert order is not None
    assert (order.market, order.exchange_order_id, order.client_order_id) == (
        "BTC-EUR",
        ORDER_ID,
        CLIENT_ID,
    )
    assert (order.side, order.order_type, order.time_in_force) == ("buy", "limit", "FOK")
    assert (order.amount, order.filled_amount, order.amount_remaining) == (D("1"), D("1"), D("0"))
    assert (order.fee_paid, order.fee_currency) == (D("0.06"), "EUR")
    assert order.restatement_reason == "feeChanged"
    (fill,) = order.fills
    assert fill.source == FillSource.REST_ORDER
    assert (fill.market, fill.exchange_order_id, fill.fill_id) == ("BTC-EUR", ORDER_ID, FILL_ID)
    assert (fill.amount, fill.price, fill.taker, fill.settled) == (D("1"), D("60"), True, True)
    assert (fill.fee, fill.fee_currency) == (D("0.06"), "EUR")
    assert fill.executed_at == datetime(2026, 12, 7, 11, 59, tzinfo=UTC)
    assert all(isinstance(value, Decimal) for value in (fill.amount, fill.price, fill.fee))


@pytest.mark.asyncio
async def test_stop_loss_order_type_maps() -> None:
    payload = without(order_payload(side="sell", orderType="stopLoss", fills=[]), "timeInForce")
    result = await read_by_order_id(respond(payload))
    assert result.order is not None
    assert (result.order.order_type, result.order.time_in_force) == ("stop_loss", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fill",
    [
        fill_payload(settled=False),
        without(without(fill_payload(settled=False), "fee"), "feeCurrency"),
    ],
)
async def test_unsettled_fill_never_passes_on_a_fee(fill: dict[str, Any]) -> None:
    payload = order_payload(status="partiallyFilled", fills=[fill])
    result = await read_by_order_id(respond(payload))
    assert result.order is not None
    (mapped,) = result.order.fills
    assert (mapped.settled, mapped.fee, mapped.fee_currency) == (False, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "defect"),
    [
        ([order_payload()], PayloadDefect.IDENTITY),
        (order_payload(market="ETH-EUR"), PayloadDefect.IDENTITY),
        (order_payload(orderId="another-order"), PayloadDefect.IDENTITY),
        (without(order_payload(), "orderId"), PayloadDefect.IDENTITY),
        (order_payload(status="cancelledFOK"), PayloadDefect.ORDER),
        (order_payload(orderType="trailingStop"), PayloadDefect.ORDER),
        (order_payload(timeInForce="DAY"), PayloadDefect.ORDER),
        (order_payload(amount=1), PayloadDefect.ORDER),
        (order_payload(amount="NaN"), PayloadDefect.ORDER),
        (order_payload(filledAmount="Infinity"), PayloadDefect.ORDER),
        (order_payload(feePaid="-0.01"), PayloadDefect.ORDER),
        (order_payload(clientOrderId="not-a-uuid"), PayloadDefect.ORDER),
        (without(order_payload(), "feePaid"), PayloadDefect.ORDER),
        (without(order_payload(), "side"), PayloadDefect.ORDER),
        (without(order_payload(), "fills"), PayloadDefect.ORDER),
        (order_payload(fills=[without(fill_payload(), "fee")]), PayloadDefect.FILL),
        (order_payload(fills=[without(fill_payload(), "feeCurrency")]), PayloadDefect.FILL),
        (order_payload(fills=[fill_payload(amount=1)]), PayloadDefect.FILL),
        (order_payload(fills=[fill_payload(price="NaN")]), PayloadDefect.FILL),
        (order_payload(fills=[fill_payload(timestamp="1796644740000")]), PayloadDefect.FILL),
        (order_payload(fills=[without(fill_payload(), "settled")]), PayloadDefect.FILL),
        (order_payload(fills=[fill_payload(), fill_payload()]), PayloadDefect.FILL),
    ],
)
async def test_invalid_payloads_are_rejected(payload: object, defect: PayloadDefect) -> None:
    result = await read_by_order_id(respond(payload))
    assert (result.outcome, result.defect, result.order) == (
        ReadOutcome.INVALID_PAYLOAD,
        defect,
        None,
    )


@pytest.mark.asyncio
async def test_client_order_id_mismatch_is_an_identity_defect() -> None:
    async with reader(respond(order_payload())) as client:
        result = await client.get_order(
            "BTC-EUR", client_order_id=UUID("00000000-0000-4000-8000-000000000001")
        )
    assert (result.outcome, result.defect) == (ReadOutcome.INVALID_PAYLOAD, PayloadDefect.IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b'{"orderId": "x", "amount": 1.5}',
        b'{"orderId": "x", "amount": NaN}',
        b'{"orderId": "x", "amount": Infinity}',
        b"not json",
    ],
)
async def test_floats_and_non_finite_json_numbers_are_rejected(content: bytes) -> None:
    result = await read_by_order_id(raw(content))
    assert (result.outcome, result.defect) == (ReadOutcome.INVALID_PAYLOAD, PayloadDefect.IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "outcome"),
    [
        (respond({"errorCode": 110, "error": "Too many requests"}, 429), ReadOutcome.RATE_LIMITED),
        (raw(b"", 429), ReadOutcome.RATE_LIMITED),
        (raw(b"", 500), ReadOutcome.UNAVAILABLE),
        (raw(b"", 503), ReadOutcome.UNAVAILABLE),
        (respond(order_payload(), 502), ReadOutcome.UNAVAILABLE),
        (raw(b"", 302), ReadOutcome.UNAVAILABLE),
        (raw(b"", 401), ReadOutcome.UNAVAILABLE),
        (respond({"errorCode": 240, "error": "No order found."}, 404), ReadOutcome.NOT_FOUND),
        (respond({"errorCode": 240, "error": "No order found."}, 400), ReadOutcome.NOT_FOUND),
        (respond({"errorCode": "240"}, 404), ReadOutcome.UNAVAILABLE),
        (respond({"errorCode": 205, "error": "Invalid parameter."}, 400), ReadOutcome.UNAVAILABLE),
        (respond({"errorCode": 305}, 200), ReadOutcome.UNAVAILABLE),
        (raising(httpx.ReadTimeout), ReadOutcome.UNAVAILABLE),
        (raising(httpx.ConnectTimeout), ReadOutcome.UNAVAILABLE),
        (raising(httpx.ConnectError), ReadOutcome.UNAVAILABLE),
        (raising(httpx.RemoteProtocolError), ReadOutcome.UNAVAILABLE),
    ],
)
async def test_failures_map_to_closed_outcomes(handler: Handler, outcome: ReadOutcome) -> None:
    result = await read_by_order_id(handler)
    assert (result.outcome, result.order, result.defect) == (outcome, None, None)


@pytest.mark.asyncio
async def test_redirects_are_never_followed() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://example.invalid/v2/order"})

    result = await read_by_order_id(handle)
    assert result.outcome == ReadOutcome.UNAVAILABLE
    assert len(requests) == 1
