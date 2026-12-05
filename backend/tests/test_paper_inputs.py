"""Synthetic documented Bitvavo payloads over a fake transport; never a real account."""

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr
from test_paper_api import MAPPING
from test_paper_trading_service import T0, make_instrument

from app.market_data.providers.bitvavo.paper_inputs import BitvavoPaperInputs
from app.market_data.transport import TransportError, WebSocketConnection
from app.paper_trading.inputs import PaperInputsUnavailableError

pytestmark = pytest.mark.asyncio

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
DELTA = T0 - EPOCH
MILLISECONDS = (DELTA.days * 86400 + DELTA.seconds) * 1000
NANOSECONDS = MILLISECONDS * 1000000


class Connection:
    def __init__(self, messages: list[object]) -> None:
        self.incoming = list(messages)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def receive(self) -> str:
        if not self.incoming:
            await asyncio.Event().wait()
        return json.dumps(self.incoming.pop(0))

    async def close(self) -> None:
        self.closed = True


class Transport:
    def __init__(self, messages: list[object]) -> None:
        self.connection = Connection(messages)
        self.connections = 0

    async def connect(self, url: str) -> WebSocketConnection:
        self.connections += 1
        return self.connection


def provider(transport: Transport) -> BitvavoPaperInputs:
    return BitvavoPaperInputs(
        transport=transport,
        api_key=SecretStr("a" * 64),
        api_secret=SecretStr("b" * 64),
        timeout_seconds=0.05,
        clock=lambda: T0 + timedelta(seconds=1),
    )


def book(**changes: object) -> dict[str, object]:
    return {
        "action": "getBook",
        "requestId": 1,
        "response": {
            "market": "BTC-EUR",
            "nonce": 123,
            "timestamp": NANOSECONDS,
            "bids": [["99", "2"]],
            "asks": [["100", "3"]],
        }
        | changes,
    }


def ticker() -> dict[str, object]:
    return {
        "action": "getTicker24h",
        "requestId": 2,
        "response": {
            "market": "BTC-EUR",
            "timestamp": MILLISECONDS + 1000,
            "last": "98",
            "volume": "5",
        },
    }


def fee_messages(**changes: object) -> list[object]:
    return [
        {"event": "authenticate", "authenticated": True},
        {
            "action": "privateGetFees",
            "requestId": 1,
            "response": {"maker": "0.0015", "taker": "0.0025"} | changes,
        },
    ]


async def test_quote_uses_bid_ask_and_original_book_event_time() -> None:
    transport = Transport([book(), ticker()])
    quote = await provider(transport).get_quote(make_instrument(), MAPPING)
    assert quote.best_bid == Decimal("99")
    assert quote.best_ask == Decimal("100")
    assert quote.last_price == Decimal("98")
    assert quote.timestamp == T0
    assert transport.connection.closed
    assert [message["action"] for message in transport.connection.sent] == [
        "getBook",
        "getTicker24h",
    ]
    # A new read with an unchanged book must not claim a newer observation.
    again = await provider(Transport([book(), ticker()])).get_quote(make_instrument(), MAPPING)
    assert again.timestamp == quote.timestamp


@pytest.mark.parametrize(
    "changes",
    [
        {"market": "ETH-EUR"},
        {"timestamp": None},
        {"timestamp": 0},
        {"bids": []},
        {"asks": []},
        {"bids": [["99", "0"]]},
        {"asks": [["100", "0"]]},
        {"bids": [["0", "1"]]},
        {"bids": [["-1", "1"]]},
        {"asks": [["0", "1"]]},
        {"asks": [["-1", "1"]]},
        {"bids": [["101", "1"]]},
    ],
)
async def test_missing_invalid_or_different_quote_is_unavailable(
    changes: dict[str, object],
) -> None:
    transport = Transport([book(**changes), ticker()])
    with pytest.raises(PaperInputsUnavailableError) as raised:
        await provider(transport).get_quote(make_instrument(), MAPPING)
    if "bids" in changes or "asks" in changes:
        assert str(raised.value) == "quote_unavailable"
    assert transport.connection.closed


async def test_mapping_is_checked_before_network() -> None:
    transport = Transport([])
    mapping = MAPPING.model_copy(update={"external_id": "ETH-EUR"})
    with pytest.raises(PaperInputsUnavailableError):
        await provider(transport).get_quote(make_instrument(), mapping)
    assert transport.connections == 0


async def test_authenticated_fees_are_scoped_signed_and_fractional() -> None:
    transport = Transport(fee_messages())
    snapshot = await provider(transport).get_account_fees(MAPPING, "EUR")
    assert snapshot.mapping == MAPPING
    assert snapshot.rates.origin.value == "account"
    assert snapshot.rates.taker_fee_rate == Decimal("0.0025")
    assert snapshot.rates.maker_fee_rate == Decimal("0.0015")
    assert snapshot.rates.observed_at == T0 + timedelta(seconds=1)
    auth, request = transport.connection.sent
    assert (
        auth["signature"]
        == hmac.new(
            ("b" * 64).encode("ascii"),
            f"{MILLISECONDS + 1000}GET/v2/websocket".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
    )
    assert request == {
        "action": "privateGetFees",
        "requestId": 1,
        "market": "BTC-EUR",
        "quote": "EUR",
    }
    assert transport.connection.closed


@pytest.mark.parametrize(
    "changes",
    [
        {"taker": None},
        {"taker": "NaN"},
        {"taker": "-0.1"},
        {"taker": "1.1"},
        {"taker": 0},
        {"market": "ETH-EUR"},
        {"quote": "USD"},
    ],
)
async def test_invalid_fees_have_no_fallback(changes: dict[str, object]) -> None:
    transport = Transport(fee_messages(**changes))
    with pytest.raises(PaperInputsUnavailableError):
        await provider(transport).get_account_fees(MAPPING, "EUR")
    assert transport.connection.closed


async def test_reported_zero_fee_is_distinct_from_missing_fee() -> None:
    rates = await provider(Transport(fee_messages(taker="0"))).get_account_fees(MAPPING, "EUR")
    assert rates.rates.taker_fee_rate == Decimal("0")


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"event": "authenticate", "authenticated": False}],
        [{"event": "error", "errorCode": 301, "error": "must-not-escape"}],
        [{"event": "authenticate", "authenticated": True}, {"errorCode": 105}],
    ],
)
async def test_timeout_and_authentication_failures_are_safe(messages: list[object]) -> None:
    transport = Transport(messages)
    with pytest.raises(PaperInputsUnavailableError) as error:
        await provider(transport).get_account_fees(MAPPING, "EUR")
    assert "must-not-escape" not in str(error.value)
    assert transport.connection.closed


async def test_transport_failure_has_no_raw_details() -> None:
    class Broken(Transport):
        async def connect(self, url: str) -> WebSocketConnection:
            raise TransportError("sensitive-transport-details")

    with pytest.raises(PaperInputsUnavailableError) as error:
        await provider(Broken([])).get_account_fees(MAPPING, "EUR")
    assert "sensitive-transport-details" not in str(error.value)
