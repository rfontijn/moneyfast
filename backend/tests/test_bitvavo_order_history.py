"""Bitvavo Get orders and Get trade history: fixed queries, signing, mapping and failures.

Only ``httpx.MockTransport`` is used: no network and never a live account.
"""

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from test_bitvavo_order_reader import (
    CLIENT_ID,
    KEY,
    NOW,
    ORDER_ID,
    SECRET,
    TIMESTAMP,
    D,
    Handler,
    raising,
    raw,
    reader,
    respond,
    without,
)
from test_bitvavo_order_reader import order_payload as own_order

from app.live_trading.bitvavo.client import list_query, trades_query
from app.live_trading.exchange import (
    ExchangeOrderPage,
    ExchangeTradePage,
    PayloadDefect,
    ReadOutcome,
)
from app.live_trading.models import FillSource

START = NOW - timedelta(hours=1)
START_MS = "1796641200000"
END_MS = TIMESTAMP
OPERATOR = 1_234_567_890_123
TRADE_ID = "108c3633-0276-4480-a902-17a01829deae"


def trade_payload(**changes: Any) -> dict[str, Any]:
    trade: dict[str, Any] = {
        "id": TRADE_ID,
        "orderId": ORDER_ID,
        "clientOrderId": str(CLIENT_ID),
        "operatorId": OPERATOR,
        "timestamp": 1796644740000,
        "market": "BTC-EUR",
        "side": "buy",
        "amount": "0.5",
        "price": "60",
        "taker": True,
        "fee": "0.03",
        "feeCurrency": "EUR",
        "settled": True,
    }
    trade.update(changes)
    return trade


def capture(requests: list[httpx.Request], body: object) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=body)

    return handle


def never_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request may be sent")


async def orders_page(handler: Handler, limit: int = 1000) -> ExchangeOrderPage:
    async with reader(handler) as client:
        return await client.get_orders("BTC-EUR", limit=limit, start=START, end=NOW)


async def trades_page(handler: Handler, limit: int = 1000) -> ExchangeTradePage:
    async with reader(handler) as client:
        return await client.get_trade_history("BTC-EUR", limit=limit, start=START, end=NOW)


def signature(path: str, query: str) -> str:
    message = f"{TIMESTAMP}GET{path}?{query}"
    return hmac.new(SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()


def with_json_literal(payload: object, field: str, literal: str) -> bytes:
    """Replace a quoted string amount by a bare JSON literal such as a float or NaN."""
    text = json.dumps(payload)
    return text.replace(f'"{field}": "0.5"', f'"{field}": {literal}', 1).encode()


# Queries and signing.


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v2/orders", "/v2/trades"])
async def test_list_reads_send_one_fixed_signed_get(path: str) -> None:
    requests: list[httpx.Request] = []
    async with reader(capture(requests, [])) as client:
        if path == "/v2/orders":
            await client.get_orders("BTC-EUR", limit=500, start=START, end=NOW)
        else:
            await client.get_trade_history("BTC-EUR", limit=500, start=START, end=NOW)

    query = f"market=BTC-EUR&limit=500&start={START_MS}&end={END_MS}"
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert request.url.raw_path.decode() == f"{path}?{query}"
    assert request.content == b""
    assert request.headers["Bitvavo-Access-Key"] == KEY
    assert request.headers["Bitvavo-Access-Timestamp"] == TIMESTAMP
    assert request.headers["Bitvavo-Access-Window"] == "5000"
    assert request.headers["Bitvavo-Access-Signature"] == signature(path, query)


def test_order_list_bounds_are_optional_and_never_cursors() -> None:
    assert list_query("BTC-EUR", limit=1, start=None, end=None) == "market=BTC-EUR&limit=1"
    query = list_query("BTC-EUR", limit=1000, start=None, end=NOW)
    assert query == f"market=BTC-EUR&limit=1000&end={END_MS}"


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"limit": 1001},
        {"limit": True},
        {"start": START + timedelta(microseconds=500)},
        {"end": NOW.replace(tzinfo=None)},
        {"start": NOW + timedelta(milliseconds=1)},
        {"market": "BTC-USD"},
        {"market": "BTC-EUR&orderId=1"},
    ],
)
def test_invalid_list_arguments_are_rejected_before_sending(arguments: dict[str, Any]) -> None:
    values: dict[str, Any] = {"market": "BTC-EUR", "limit": 10, "start": START, "end": NOW}
    values.update(arguments)
    market = values.pop("market")
    with pytest.raises(ValueError):
        list_query(market, **values)
    with pytest.raises(ValueError):
        trades_query(market, **values)


def test_trade_window_is_at_most_24_hours() -> None:
    day = timedelta(hours=24)
    assert trades_query("BTC-EUR", limit=1, start=NOW - day, end=NOW).startswith("market=")
    with pytest.raises(ValueError):
        trades_query("BTC-EUR", limit=1, start=NOW - day - timedelta(milliseconds=1), end=NOW)


@pytest.mark.asyncio
async def test_invalid_arguments_send_no_request() -> None:
    async with reader(never_called) as client:
        with pytest.raises(ValueError):
            await client.get_orders("BTC-EUR", limit=0)
        with pytest.raises(ValueError):
            await client.get_trade_history(
                "BTC-EUR", limit=10, start=NOW - timedelta(hours=25), end=NOW
            )


# Get orders mapping.


@pytest.mark.asyncio
async def test_order_page_separates_own_and_external_orders() -> None:
    external = without(own_order(orderId="external-1"), "clientOrderId")
    page = await orders_page(respond([own_order(), external]))

    assert page.outcome == ReadOutcome.FOUND
    assert page.external_order_ids == ("external-1",)
    (order,) = page.orders
    assert (order.exchange_order_id, order.client_order_id) == (ORDER_ID, CLIENT_ID)
    assert order.fills[0].source == FillSource.REST_ORDER


@pytest.mark.asyncio
async def test_empty_order_page_is_found() -> None:
    page = await orders_page(respond([]))
    assert (page.outcome, page.orders, page.external_order_ids) == (ReadOutcome.FOUND, (), ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "defect"),
    [
        ({"orderId": ORDER_ID}, PayloadDefect.IDENTITY),
        ([own_order(market="ETH-EUR")], PayloadDefect.IDENTITY),
        ([own_order(orderId="")], PayloadDefect.IDENTITY),
        (["not an order"], PayloadDefect.IDENTITY),
        ([own_order(), own_order()], PayloadDefect.IDENTITY),
        ([own_order(status="rejected")], PayloadDefect.ORDER),
        ([own_order(clientOrderId="not-a-uuid")], PayloadDefect.ORDER),
        ([own_order(fills=[{"id": "fill", "settled": True}])], PayloadDefect.FILL),
    ],
)
async def test_one_malformed_order_invalidates_the_page(
    body: object, defect: PayloadDefect
) -> None:
    page = await orders_page(respond(body))
    assert (page.outcome, page.defect, page.orders) == (ReadOutcome.INVALID_PAYLOAD, defect, ())


@pytest.mark.asyncio
async def test_float_amount_in_order_page_is_invalid() -> None:
    page = await orders_page(raw(with_json_literal([own_order(amount="0.5")], "amount", "0.5")))
    assert page.outcome == ReadOutcome.INVALID_PAYLOAD


# Get trade history mapping.


@pytest.mark.asyncio
async def test_settled_trade_maps_to_a_rest_trades_fill() -> None:
    page = await trades_page(respond([trade_payload(side="unexpected")]))

    assert page.outcome == ReadOutcome.FOUND
    (trade,) = page.trades
    assert (trade.client_order_id, trade.operator_id) == (CLIENT_ID, OPERATOR)
    fill = trade.fill
    assert (fill.market, fill.exchange_order_id, fill.fill_id) == ("BTC-EUR", ORDER_ID, TRADE_ID)
    assert (fill.amount, fill.price, fill.fee, fill.fee_currency) == (
        D("0.5"),
        D("60"),
        D("0.03"),
        "EUR",
    )
    assert fill.source == FillSource.REST_TRADES
    assert fill.executed_at == datetime(2026, 12, 7, 11, 59, tzinfo=UTC)


@pytest.mark.asyncio
async def test_unsettled_trade_never_passes_on_a_fee() -> None:
    page = await trades_page(respond([trade_payload(settled=False, fee="0.01")]))
    fill = page.trades[0].fill
    assert (fill.settled, fill.fee, fill.fee_currency) == (False, None, None)


@pytest.mark.asyncio
async def test_trade_without_client_order_id_is_kept_for_attribution() -> None:
    page = await trades_page(respond([without(trade_payload(), "clientOrderId")]))
    assert page.trades[0].client_order_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "defect"),
    [
        ({"id": TRADE_ID}, PayloadDefect.IDENTITY),
        ([trade_payload(market="ETH-EUR")], PayloadDefect.IDENTITY),
        ([without(trade_payload(), "fee")], PayloadDefect.FILL),
        ([without(trade_payload(), "feeCurrency")], PayloadDefect.FILL),
        ([trade_payload(fee="-0.01")], PayloadDefect.FILL),
        ([trade_payload(operatorId="1")], PayloadDefect.FILL),
        ([trade_payload(operatorId=True)], PayloadDefect.FILL),
        ([trade_payload(operatorId=2**63)], PayloadDefect.FILL),
        ([without(trade_payload(), "operatorId")], PayloadDefect.FILL),
        ([trade_payload(clientOrderId="not-a-uuid")], PayloadDefect.FILL),
        ([trade_payload(amount="NaN")], PayloadDefect.FILL),
        ([trade_payload(), trade_payload()], PayloadDefect.FILL),
    ],
)
async def test_one_malformed_trade_invalidates_the_page(
    body: object, defect: PayloadDefect
) -> None:
    page = await trades_page(respond(body))
    assert (page.outcome, page.defect, page.trades) == (ReadOutcome.INVALID_PAYLOAD, defect, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["0.5", "NaN", "Infinity"])
async def test_bare_json_numbers_in_trades_are_invalid(literal: str) -> None:
    page = await trades_page(raw(with_json_literal([trade_payload()], "amount", literal)))
    assert page.outcome == ReadOutcome.INVALID_PAYLOAD


# Failure outcomes and secrecy.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "outcome"),
    [
        (respond({"errorCode": 110}, status=429), ReadOutcome.RATE_LIMITED),
        (respond({}, status=503), ReadOutcome.UNAVAILABLE),
        (respond({"errorCode": 205, "error": "invalid"}, status=400), ReadOutcome.UNAVAILABLE),
        # "Order not found" has no meaning for a list read.
        (respond({"errorCode": 240}, status=404), ReadOutcome.UNAVAILABLE),
        (raising(httpx.ReadTimeout), ReadOutcome.UNAVAILABLE),
        (raising(httpx.ConnectError), ReadOutcome.UNAVAILABLE),
        (raw(b"not json"), ReadOutcome.INVALID_PAYLOAD),
    ],
)
async def test_list_read_failures_map_to_closed_outcomes(
    handler: Handler, outcome: ReadOutcome
) -> None:
    assert (await orders_page(handler)).outcome == outcome
    assert (await trades_page(handler)).outcome == outcome


@pytest.mark.asyncio
async def test_list_reads_never_expose_credentials(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []
    await orders_page(capture(requests, []))
    await trades_page(raising(httpx.ConnectError))
    await trades_page(respond({}, status=500))
    async with reader(never_called) as client:
        shown = repr(client)
    secret_values = [KEY, SECRET, requests[0].headers["Bitvavo-Access-Signature"]]

    logged = caplog.text + "".join(repr(record.__dict__) for record in caplog.records)
    for value in secret_values:
        assert value not in logged
        assert value not in shown
