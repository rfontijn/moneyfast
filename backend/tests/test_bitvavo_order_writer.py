"""TASK-025D2: Bitvavo order writer and market terms, as contract tests.

Only ``httpx.MockTransport`` is used: no network, never a live account or real credentials.
Response fixtures follow the documented Create order and Get markets schemas (TASK-025D0, S1
and S2); they are not recordings of live responses.
"""

import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr
from test_live_execution import (
    FakeLedger,
    FakeTerms,
    exec_terms,
    risk_input,
)
from test_risk_engine import T0, make_limits

from app.live_trading import limits
from app.live_trading.bitvavo import (
    BitvavoMarketTermsProvider,
    BitvavoOrderWriter,
    MarketTermsUnavailableError,
)
from app.live_trading.bitvavo.market_terms import parse_market_terms
from app.live_trading.bitvavo.order_writer import (
    entry_body,
    plain_decimal,
    stop_body,
)
from app.live_trading.exchange import (
    EntryPlacement,
    ExchangeOrderWriter,
    StopPlacement,
    SubmitOutcome,
    SubmitResult,
)
from app.live_trading.execution import (
    LiveExecutionConfig,
    LiveExecutionService,
    SubmissionOutcome,
)
from app.live_trading.models import TriggerReference
from app.risk import RiskEngine

KEY = "test-trade-key-0001"
SECRET = "test-trade-secret-0001"
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
TIMESTAMP = "1796644800000"
ORDER_ID = "95d92d6c-ecf0-4960-a608-9953ef71652e"
CLIENT_ID = UUID("2f1e0d3c-4b5a-4968-8776-655443322110")
OPERATOR = 7
D = Decimal
Handler = Callable[[httpx.Request], httpx.Response]

ENTRY = EntryPlacement(
    market="BTC-EUR",
    client_order_id=CLIENT_ID,
    operator_id=OPERATOR,
    amount=D("0.50000000"),
    limit_price=D("100.50"),
)
STOP = StopPlacement(
    market="BTC-EUR",
    client_order_id=CLIENT_ID,
    operator_id=OPERATOR,
    amount=D("0.4985"),
    trigger_price=D("90.00"),
    trigger_reference=TriggerReference.LAST_TRADE,
)


def entry_response(**changes: Any) -> dict[str, Any]:
    """Create order response for a FOK limit buy, per the documented schema (S1)."""
    payload: dict[str, Any] = {
        "orderId": ORDER_ID,
        "market": "BTC-EUR",
        "created": 1796644800000,
        "updated": 1796644800000,
        "status": "filled",
        "side": "buy",
        "orderType": "limit",
        "clientOrderId": str(CLIENT_ID),
        "amount": "0.5",
        "amountRemaining": "0",
        "price": "100.5",
        "onHold": "0",
        "onHoldCurrency": "EUR",
        "filledAmount": "0.5",
        "filledAmountQuote": "50.25",
        "feePaid": "0",
        "feeCurrency": "EUR",
        "fills": [],
        "selfTradePrevention": "decrementAndCancel",
        "visible": True,
        "timeInForce": "FOK",
        "postOnly": False,
        "operatorId": OPERATOR,
    }
    payload.update(changes)
    return payload


def stop_response(**changes: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "orderId": ORDER_ID,
        "market": "BTC-EUR",
        "created": 1796644800000,
        "updated": 1796644800000,
        "status": "awaitingTrigger",
        "side": "sell",
        "orderType": "stopLoss",
        "clientOrderId": str(CLIENT_ID),
        "amount": "0.4985",
        "amountRemaining": "0.4985",
        "triggerAmount": "90",
        "triggerType": "price",
        "triggerReference": "lastTrade",
        "fills": [],
        "operatorId": OPERATOR,
    }
    payload.update(changes)
    return payload


class Recorder:
    """Answers every request with one scripted response or exception and records it."""

    def __init__(self, *, status: int = 200, body: object = None, raw: bytes | None = None) -> None:
        self.status = status
        self.body = body
        self.raw = raw
        self.error: Exception | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=self.body)


def writer(handler: Handler) -> BitvavoOrderWriter:
    return BitvavoOrderWriter(
        api_key=SecretStr(KEY),
        api_secret=SecretStr(SECRET),
        clock=lambda: NOW,
        window_ms=5000,
        transport=httpx.MockTransport(handler),
    )


def writer_satisfies_the_protocol(order_writer: BitvavoOrderWriter) -> ExchangeOrderWriter:
    """Checked by mypy."""
    return order_writer


# Request contract.


def test_entry_body_is_exactly_a_fok_limit_buy() -> None:
    assert entry_body(ENTRY) == {
        "market": "BTC-EUR",
        "side": "buy",
        "orderType": "limit",
        "amount": "0.5",
        "price": "100.5",
        "timeInForce": "FOK",
        "clientOrderId": str(CLIENT_ID),
        "operatorId": 7,
    }


@pytest.mark.parametrize(
    ("reference", "wire"),
    [
        (TriggerReference.LAST_TRADE, "lastTrade"),
        (TriggerReference.BEST_BID, "bestBid"),
        (TriggerReference.BEST_ASK, "bestAsk"),
        (TriggerReference.MID_PRICE, "midPrice"),
    ],
)
def test_stop_body_is_a_standalone_stop_loss_without_group(
    reference: TriggerReference, wire: str
) -> None:
    body = stop_body(STOP.model_copy(update={"trigger_reference": reference}))
    assert body == {
        "market": "BTC-EUR",
        "side": "sell",
        "orderType": "stopLoss",
        "amount": "0.4985",
        "triggerType": "price",
        "triggerAmount": "90",
        "triggerReference": wire,
        "clientOrderId": str(CLIENT_ID),
        "operatorId": 7,
    }
    assert "codGroupId" not in body


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("1.000000000000000000", "1"),
        ("1E+2", "100"),
        ("0.00000001", "0.00000001"),
        ("12345678901234567890.123456789012345678", "12345678901234567890.123456789012345678"),
    ],
)
def test_decimals_are_sent_positionally_and_exactly(value: str, text: str) -> None:
    assert plain_decimal(D(value)) == text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["entry", "stop"])
async def test_one_signed_post_to_the_fixed_path(kind: str) -> None:
    recorder = Recorder(body=entry_response() if kind == "entry" else stop_response())
    async with writer(recorder) as client:
        if kind == "entry":
            result = await client.place_fok_entry(ENTRY)
        else:
            result = await client.place_protective_stop(STOP)

    assert result == SubmitResult(outcome=SubmitOutcome.ACCEPTED, exchange_order_id=ORDER_ID)
    [request] = recorder.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.bitvavo.com/v2/order")
    body = request.content
    assert json.loads(body) == (entry_body(ENTRY) if kind == "entry" else stop_body(STOP))
    expected = hmac.new(
        SECRET.encode(), TIMESTAMP.encode() + b"POST/v2/order" + body, hashlib.sha256
    ).hexdigest()
    assert request.headers["Bitvavo-Access-Key"] == KEY
    assert request.headers["Bitvavo-Access-Signature"] == expected
    assert request.headers["Bitvavo-Access-Timestamp"] == TIMESTAMP
    assert request.headers["Bitvavo-Access-Window"] == "5000"
    assert request.headers["Content-Type"] == "application/json"


# Response classification (B-12).


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, {"errorCode": 205, "error": "Invalid parameter"}, (SubmitOutcome.REJECTED, True)),
        (400, {"errorCode": 216, "error": "Insufficient balance"}, (SubmitOutcome.REJECTED, True)),
        (400, {"errorCode": 220, "error": "clientOrderId exists"}, (SubmitOutcome.REJECTED, False)),
        (503, {"errorCode": 109, "error": "Timed out"}, (SubmitOutcome.REJECTED, False)),
        (429, {"errorCode": 105, "error": "Rate limited"}, (SubmitOutcome.REJECTED, False)),
        (404, {"errorCode": 240, "error": "Not found"}, (SubmitOutcome.REJECTED, False)),
        (400, {"error": "no code"}, (SubmitOutcome.UNKNOWN, False)),
        (400, {"errorCode": "205"}, (SubmitOutcome.UNKNOWN, False)),
        (302, {"errorCode": 205}, (SubmitOutcome.UNKNOWN, False)),
        (200, {"errorCode": 205}, (SubmitOutcome.UNKNOWN, False)),
        (200, [entry_response()], (SubmitOutcome.UNKNOWN, False)),
    ],
)
async def test_error_responses_are_rejections_only_with_a_code(
    status: int, body: object, expected: tuple[SubmitOutcome, bool]
) -> None:
    recorder = Recorder(status=status, body=body)
    async with writer(recorder) as client:
        result = await client.place_fok_entry(ENTRY)
    assert (result.outcome, result.definitively_rejected) == expected
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b"<html>Bad gateway</html>",
        b"",
        b'{"orderId": "' + ORDER_ID.encode() + b'", "amount": 0.5}',
        b'{"errorCode": NaN}',
    ],
)
async def test_unreadable_bodies_are_unknown(raw: bytes) -> None:
    for status in (200, 400, 502):
        recorder = Recorder(status=status, raw=raw)
        async with writer(recorder) as client:
            result = await client.place_fok_entry(ENTRY)
        assert result.outcome == SubmitOutcome.UNKNOWN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"clientOrderId": "00000000-0000-4000-8000-000000000000"},
        {"market": "ETH-EUR"},
        {"side": "sell"},
        {"orderType": "market"},
        {"timeInForce": "GTC"},
        {"operatorId": 8},
        {"orderId": ""},
        {"orderId": "bad id/../"},
        {"orderId": 12},
    ],
)
async def test_accepted_only_when_the_response_confirms_this_order(
    changes: dict[str, Any],
) -> None:
    recorder = Recorder(body=entry_response(**changes))
    async with writer(recorder) as client:
        result = await client.place_fok_entry(ENTRY)
    assert result.outcome == SubmitOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_missing_optional_echo_fields_do_not_block_acceptance() -> None:
    payload = {
        key: value
        for key, value in entry_response().items()
        if key not in {"operatorId", "timeInForce"}
    }
    async with writer(Recorder(body=payload)) as client:
        result = await client.place_fok_entry(ENTRY)
    assert result.outcome == SubmitOutcome.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError],
)
async def test_transport_failures_are_unknown_and_never_retried(
    error: type[httpx.TransportError], caplog: pytest.LogCaptureFixture
) -> None:
    recorder = Recorder()
    recorder.error = error("secret-free failure")
    with caplog.at_level(logging.INFO):
        async with writer(recorder) as client:
            result = await client.place_protective_stop(STOP)
    assert result == SubmitResult(outcome=SubmitOutcome.UNKNOWN)
    assert len(recorder.requests) == 1
    assert "outcome unknown" in caplog.text


@pytest.mark.asyncio
async def test_credentials_and_signature_never_leak(caplog: pytest.LogCaptureFixture) -> None:
    recorder = Recorder(status=400, body={"errorCode": 205})
    with caplog.at_level(logging.DEBUG):
        async with writer(recorder) as client:
            await client.place_fok_entry(ENTRY)
            text = repr(client)
    signature = recorder.requests[0].headers["Bitvavo-Access-Signature"]
    for secret in (KEY, SECRET, signature):
        assert secret not in caplog.text
        assert secret not in text


@pytest.mark.parametrize(
    "credentials", [("", SECRET), (KEY, ""), ("kéy", SECRET), (KEY, "line\nbreak")]
)
def test_credentials_must_be_printable_ascii(credentials: tuple[str, str]) -> None:
    key, secret = credentials
    with pytest.raises(ValueError):
        BitvavoOrderWriter(api_key=SecretStr(key), api_secret=SecretStr(secret))


def test_writer_has_no_other_order_operation() -> None:
    public = {name for name in vars(BitvavoOrderWriter) if not name.startswith("_")}
    assert public == {"aclose", "place_fok_entry", "place_protective_stop"}


# Market terms (Get markets, S2).


def market_payload(**changes: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "market": "BTC-EUR",
        "status": "trading",
        "base": "BTC",
        "quote": "EUR",
        "pricePrecision": None,
        "minOrderInBaseAsset": "0.0001",
        "minOrderInQuoteAsset": "5",
        "maxOrderInBaseAsset": "1000000000",
        "maxOrderInQuoteAsset": "1000000000",
        "quantityDecimals": 8,
        "notionalDecimals": 2,
        "tickSize": "0.01",
        "maxOpenOrders": 100,
        "feeCategory": "A",
        "orderTypes": ["market", "limit", "stopLoss", "stopLossLimit"],
    }
    payload.update(changes)
    return payload


def parse(payload: object) -> Any:
    return parse_market_terms(json.dumps(payload).encode(), market="BTC-EUR", observed_at=NOW)


def test_documented_market_maps_to_live_terms() -> None:
    terms = parse(market_payload())
    assert terms.trading
    assert (terms.tick_size, terms.quantity_decimals) == (D("0.01"), 8)
    assert (terms.min_base, terms.min_quote) == (D("0.0001"), D("5"))
    assert terms.order_types == frozenset({"limit", "stop_loss"})
    assert terms.observed_at == NOW
    assert parse([market_payload(quantityDecimals="8")]) == terms


@pytest.mark.parametrize("status", ["halted", "auction", "auctionMatching"])
def test_only_trading_status_is_trading(status: str) -> None:
    assert not parse(market_payload(status=status)).trading


def test_missing_stop_loss_type_is_reported_not_assumed() -> None:
    assert parse(market_payload(orderTypes=["limit"])).order_types == frozenset({"limit"})


@pytest.mark.parametrize(
    "payload",
    [
        market_payload(market="ETH-EUR"),
        {key: value for key, value in market_payload().items() if key != "orderTypes"},
        {key: value for key, value in market_payload().items() if key != "tickSize"},
        market_payload(tickSize="0"),
        market_payload(minOrderInQuoteAsset=None),
        market_payload(quantityDecimals=19),
        market_payload(orderTypes="limit"),
        [market_payload(), market_payload()],
        [],
        "BTC-EUR",
    ],
)
def test_incomplete_or_foreign_market_terms_fail_closed(payload: object) -> None:
    with pytest.raises(MarketTermsUnavailableError):
        parse(payload)


def test_float_tick_size_is_rejected() -> None:
    raw = json.dumps(market_payload()).replace('"0.01"', "0.01").encode()
    with pytest.raises(MarketTermsUnavailableError):
        parse_market_terms(raw, market="BTC-EUR", observed_at=NOW)


@pytest.mark.asyncio
async def test_market_terms_use_one_public_get() -> None:
    recorder = Recorder(body=market_payload())
    provider = BitvavoMarketTermsProvider(
        clock=lambda: NOW, transport=httpx.MockTransport(recorder)
    )
    async with provider:
        terms = await provider.market_terms("BTC-EUR")
    assert terms.market == "BTC-EUR"
    [request] = recorder.requests
    assert (request.method, str(request.url)) == (
        "GET",
        "https://api.bitvavo.com/v2/markets?market=BTC-EUR",
    )
    assert not any(name.lower().startswith("bitvavo-access") for name in request.headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["status", "transport", "market"])
async def test_market_terms_failures_raise(failure: str) -> None:
    recorder = Recorder(status=503 if failure == "status" else 200, body=market_payload())
    if failure == "transport":
        recorder.error = httpx.ConnectError("down")
    provider = BitvavoMarketTermsProvider(
        clock=lambda: NOW, transport=httpx.MockTransport(recorder)
    )
    async with provider:
        with pytest.raises(MarketTermsUnavailableError):
            await provider.market_terms("btc-eur" if failure == "market" else "BTC-EUR")


# The workflow with the Bitvavo writer over a mock transport.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "outcome", "last_call"),
    [
        (200, None, SubmissionOutcome.SUBMITTED, "mark_submitting"),
        (400, {"errorCode": 216}, SubmissionOutcome.REJECTED, "mark_rejected"),
        (503, {"errorCode": 109}, SubmissionOutcome.UNKNOWN, "mark_unknown"),
    ],
)
async def test_workflow_sends_exactly_one_bitvavo_request(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: object,
    outcome: SubmissionOutcome,
    last_call: str,
) -> None:
    monkeypatch.setattr(limits, "LIVE_ORDER_SUBMISSION_VERIFIED", True)
    approval, spec = exec_terms()
    response = entry_response(
        clientOrderId=str(spec.client_order_id), operatorId=approval.operator_id
    )
    recorder = Recorder(status=status, body=response if body is None else body)
    log: list[str] = []
    order_writer = BitvavoOrderWriter(
        api_key=SecretStr(KEY),
        api_secret=SecretStr(SECRET),
        clock=lambda: T0,
        transport=httpx.MockTransport(recorder),
    )
    async with order_writer:
        service = LiveExecutionService(
            FakeLedger(log),
            order_writer,
            FakeTerms(),
            RiskEngine(make_limits()),
            lambda: T0,
            config=LiveExecutionConfig(enabled=True, operator_id=approval.operator_id),
        )
        result = await service.submit_entry(approval, spec, risk_input())

    assert result.outcome == outcome
    assert len(recorder.requests) == 1
    assert json.loads(recorder.requests[0].content)["clientOrderId"] == str(spec.client_order_id)
    assert log[-1] == last_call
