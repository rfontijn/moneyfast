"""Bitvavo trading-rules provider tests with an in-memory transport; no network is used.

Payloads are synthetic and follow the documented ``getMarkets`` response
(https://docs.bitvavo.com/docs/websocket-api/get-markets/); they are not live data.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

import pytest

from app.domain.market import (
    InstrumentId,
    MarketStatus,
    ProviderInstrumentMapping,
    TradingRules,
    new_instrument_id,
)
from app.market_data.providers.bitvavo import BitvavoTradingRulesProvider
from app.market_data.trading_rules import TradingRulesUnavailableError
from app.market_data.transport import (
    TransportClosedError,
    TransportError,
    TransportRateLimitedError,
)

pytestmark = pytest.mark.asyncio

URL = "wss://example.invalid/v2/"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC_ID = new_instrument_id()
_ABSENT = object()

DOCUMENTED_MARKET: dict[str, Any] = {
    "market": "BTC-EUR",
    "status": "trading",
    "base": "BTC",
    "quote": "EUR",
    "pricePrecision": None,
    "minOrderInBaseAsset": "0.00006100",
    "minOrderInQuoteAsset": "5.00",
    "maxOrderInBaseAsset": "1000000000.00000000",
    "maxOrderInQuoteAsset": "1000000000.00",
    "quantityDecimals": 8,
    "notionalDecimals": 2,
    "tickSize": "0.00001",
    "maxOpenOrders": 100,
    "feeCategory": "A",
    "orderTypes": ["market", "limit"],
}


def response(market: object, request_id: int = 1) -> dict[str, Any]:
    return {"action": "getMarkets", "requestId": request_id, "response": market}


def market(**changes: object) -> dict[str, Any]:
    entry = {**DOCUMENTED_MARKET, **changes}
    return {key: value for key, value in entry.items() if value is not _ABSENT}


# -- fakes ------------------------------------------------------------------------------


class FakeConnection:
    """Replays scripted messages; hangs once the script is exhausted."""

    def __init__(self, *incoming: object) -> None:
        self.incoming = list(incoming)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def receive(self) -> str:
        if not self.incoming:
            await asyncio.Event().wait()
        item = self.incoming.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, str) else json.dumps(item)

    async def close(self) -> None:
        self.closed = True


class FakeTransport:
    """Returns one connection or raises; ``None`` makes ``connect`` hang."""

    def __init__(self, item: FakeConnection | BaseException | None) -> None:
        self.item = item
        self.urls: list[str] = []

    async def connect(self, url: str) -> FakeConnection:
        self.urls.append(url)
        if self.item is None:
            await asyncio.Event().wait()
        if isinstance(self.item, BaseException):
            raise self.item
        assert self.item is not None
        return self.item


class FakeMappings:
    def __init__(
        self,
        mapping: ProviderInstrumentMapping | None = None,
        error: Exception | None = None,
    ) -> None:
        self.mapping = mapping
        self.error = error

    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None:
        if self.error is not None:
            raise self.error
        if self.mapping is None or self.mapping.instrument_id != instrument_id:
            return None
        return self.mapping


BTC_MAPPING = ProviderInstrumentMapping(
    instrument_id=BTC_ID, source="bitvavo", external_id="BTC-EUR"
)


def provider(
    transport: FakeTransport,
    mappings: FakeMappings | None = None,
    *,
    clock: datetime = T0,
    response_timeout: float = 1,
    connect_timeout: float = 1,
) -> BitvavoTradingRulesProvider:
    return BitvavoTradingRulesProvider(
        url=URL,
        transport=transport,
        mappings=FakeMappings(BTC_MAPPING) if mappings is None else mappings,
        connect_timeout=connect_timeout,
        response_timeout=response_timeout,
        clock=lambda: clock,
    )


async def fetch(*incoming: object) -> tuple[TradingRules, FakeConnection]:
    connection = FakeConnection(*incoming)
    rules = await provider(FakeTransport(connection)).get_trading_rules(BTC_ID)
    return rules, connection


async def unavailable(*incoming: object) -> tuple[str, FakeConnection]:
    connection = FakeConnection(*incoming)
    with pytest.raises(TradingRulesUnavailableError) as info:
        await provider(FakeTransport(connection)).get_trading_rules(BTC_ID)
    return str(info.value), connection


# -- successful normalization ---------------------------------------------------------------


async def test_documented_market_is_normalized_exactly() -> None:
    transport = FakeTransport(FakeConnection(response(market())))
    rules = await provider(transport).get_trading_rules(BTC_ID)
    connection = transport.item
    assert isinstance(connection, FakeConnection)

    assert rules == TradingRules(
        instrument_id=BTC_ID,
        source="bitvavo",
        observed_at=T0,
        market_status=MarketStatus.OPEN,
        price_step=Decimal("0.00001"),
        quantity_step=Decimal("0.00000001"),
        minimum_base_quantity=Decimal("0.00006100"),
        minimum_quote_notional=Decimal("5.00"),
    )
    # Exact representations, not merely numerically equal values.
    assert rules.price_step is not None and rules.price_step.as_tuple() == (0, (1,), -5)
    assert rules.quantity_step is not None and rules.quantity_step.as_tuple() == (0, (1,), -8)
    assert str(rules.minimum_base_quantity) == "0.00006100"
    assert str(rules.minimum_quote_notional) == "5.00"
    assert rules.observed_at.utcoffset() == timedelta(0)
    assert transport.urls == [URL]
    assert connection.sent == [{"action": "getMarkets", "requestId": 1, "market": "BTC-EUR"}]
    assert connection.closed


@pytest.mark.parametrize(
    ("decimals", "step"),
    [(0, Decimal("1")), (2, Decimal("0.01")), ("4", Decimal("0.0001")), (40, Decimal("1E-40"))],
)
async def test_quantity_decimals_become_a_step(decimals: object, step: Decimal) -> None:
    rules, _ = await fetch(response(market(quantityDecimals=decimals)))
    assert rules.quantity_step == step
    assert rules.quantity_step is not None and rules.quantity_step.as_tuple().digits == (1,)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("trading", MarketStatus.OPEN),
        ("halted", MarketStatus.CLOSED),
        ("auction", MarketStatus.UNKNOWN),
        ("auctionMatching", MarketStatus.UNKNOWN),
        ("somethingNew", MarketStatus.UNKNOWN),
        (None, MarketStatus.UNKNOWN),
        (_ABSENT, MarketStatus.UNKNOWN),
    ],
)
async def test_only_trading_is_open(status: object, expected: MarketStatus) -> None:
    rules, _ = await fetch(response(market(status=status)))
    assert rules.market_status is expected


async def test_missing_optional_fields_stay_unknown() -> None:
    rules, _ = await fetch(response({"market": "BTC-EUR"}))
    assert rules.market_status is MarketStatus.UNKNOWN
    assert rules.price_step is None
    assert rules.quantity_step is None
    assert rules.minimum_base_quantity is None
    assert rules.minimum_quote_notional is None


@pytest.mark.parametrize(
    "field", ["tickSize", "quantityDecimals", "minOrderInBaseAsset", "minOrderInQuoteAsset"]
)
async def test_null_rule_stays_unknown(field: str) -> None:
    rules, _ = await fetch(response(market(**{field: None})))
    values = {
        "tickSize": rules.price_step,
        "quantityDecimals": rules.quantity_step,
        "minOrderInBaseAsset": rules.minimum_base_quantity,
        "minOrderInQuoteAsset": rules.minimum_quote_notional,
    }
    assert values.pop(field) is None
    assert all(value is not None for value in values.values())


async def test_deprecated_price_precision_is_never_used_as_a_step() -> None:
    rules, _ = await fetch(response(market(pricePrecision=5, tickSize=_ABSENT)))
    assert rules.price_step is None


async def test_identical_duplicates_are_accepted() -> None:
    rules, _ = await fetch(response([market(), market()]))
    assert rules.price_step == Decimal("0.00001")


async def test_unrelated_messages_are_skipped() -> None:
    rules, connection = await fetch(
        {"event": "subscribed", "subscriptions": {}},
        response(market(tickSize="9"), request_id=7),
        {"action": "getTicker", "requestId": 1, "response": {}},
        response(market()),
    )
    assert rules.price_step == Decimal("0.00001")
    assert connection.closed


async def test_result_is_independent_of_the_global_decimal_context() -> None:
    expected, _ = await fetch(response(market()))
    with localcontext() as context:
        context.prec = 1
        rules, _ = await fetch(response(market()))
    assert rules == expected
    assert rules.quantity_step is not None and rules.quantity_step.as_tuple() == (0, (1,), -8)


async def test_normalization_is_deterministic() -> None:
    connection = FakeConnection(response(market()))
    transport = FakeTransport(connection)
    rules_provider = provider(transport)
    first = await rules_provider.get_trading_rules(BTC_ID)
    connection.incoming.append(response(market(), request_id=2))
    second = await rules_provider.get_trading_rules(BTC_ID)
    assert first == second
    assert [message["requestId"] for message in connection.sent] == [1, 2]


# -- invalid data -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"tickSize": "0"},
        {"tickSize": "-0.01"},
        {"tickSize": "1e-5"},
        {"tickSize": "abc"},
        {"tickSize": 0.01},
        {"quantityDecimals": -1},
        {"quantityDecimals": 41},
        {"quantityDecimals": True},
        {"quantityDecimals": "4.0"},
        {"quantityDecimals": 1.5},
        {"minOrderInBaseAsset": "0"},
        {"minOrderInBaseAsset": "-1"},
        {"minOrderInQuoteAsset": "0.00"},
        {"minOrderInQuoteAsset": 5},
        {"status": 1},
        {"market": _ABSENT},
        {"market": 42},
    ],
)
async def test_invalid_field_makes_the_response_unavailable(changes: dict[str, object]) -> None:
    payload = json.dumps(response(market(**changes)))
    reason, connection = await unavailable(payload)
    assert reason.startswith("invalid market data")
    assert connection.closed


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        "[1, 2]",
        json.dumps({"action": "getMarkets", "requestId": 1}),
        json.dumps(response("BTC-EUR")),
        json.dumps(response([])),
        json.dumps(response(["BTC-EUR"])),
    ],
)
async def test_invalid_payload_is_unavailable(message: str) -> None:
    _, connection = await unavailable(message)
    assert connection.closed


async def test_different_market_is_rejected() -> None:
    reason, _ = await unavailable(response(market(market="ETH-EUR")))
    assert reason == "response contains a different market"


async def test_list_with_another_market_is_rejected() -> None:
    reason, _ = await unavailable(response([market(), market(market="ETH-EUR")]))
    assert reason == "response contains a different market"


async def test_conflicting_duplicates_are_rejected() -> None:
    reason, _ = await unavailable(response([market(), market(tickSize="0.0001")]))
    assert reason == "conflicting duplicate market data"


async def test_naive_observation_time_is_rejected() -> None:
    connection = FakeConnection(response(market()))
    rules_provider = provider(FakeTransport(connection), clock=datetime(2026, 1, 5, 10, 0))
    with pytest.raises(TradingRulesUnavailableError):
        await rules_provider.get_trading_rules(BTC_ID)


async def test_raw_payload_values_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        reason, _ = await unavailable(response(market(tickSize="SENSITIVE-VALUE")))
    assert "tickSize" in reason
    assert "SENSITIVE-VALUE" not in reason
    assert "SENSITIVE-VALUE" not in caplog.text
    assert any(getattr(r, "event", None) == "trading_rules.unavailable" for r in caplog.records)


# -- instrument mapping -------------------------------------------------------------------------


async def test_missing_mapping_is_unavailable_without_connecting() -> None:
    transport = FakeTransport(FakeConnection(response(market())))
    with pytest.raises(TradingRulesUnavailableError, match="no bitvavo mapping"):
        await provider(transport, FakeMappings(None)).get_trading_rules(BTC_ID)
    assert transport.urls == []


@pytest.mark.parametrize(
    "mapping",
    [
        ProviderInstrumentMapping(instrument_id=BTC_ID, source="other", external_id="BTC-EUR"),
        ProviderInstrumentMapping(
            instrument_id=new_instrument_id(), source="bitvavo", external_id="BTC-EUR"
        ),
    ],
)
async def test_mismatching_mapping_is_unavailable(mapping: ProviderInstrumentMapping) -> None:
    class AnyMapping(FakeMappings):
        async def get_mapping(
            self, instrument_id: InstrumentId, source: str
        ) -> ProviderInstrumentMapping | None:
            return mapping

    transport = FakeTransport(FakeConnection(response(market())))
    with pytest.raises(TradingRulesUnavailableError, match="does not match"):
        await provider(transport, AnyMapping()).get_trading_rules(BTC_ID)
    assert transport.urls == []


async def test_mapping_lookup_failure_is_unavailable() -> None:
    transport = FakeTransport(FakeConnection(response(market())))
    mappings = FakeMappings(error=RuntimeError("db://user:secret@host"))
    with pytest.raises(TradingRulesUnavailableError) as info:
        await provider(transport, mappings).get_trading_rules(BTC_ID)
    assert "secret" not in str(info.value)
    assert info.value.__cause__ is None


# -- errors, rate limiting, timeouts and connection handling ----------------------------------


async def test_error_response_is_unavailable() -> None:
    reason, connection = await unavailable(
        {"action": "getMarkets", "requestId": 1, "errorCode": 205, "error": "market invalid"}
    )
    assert reason == "bitvavo error response (errorCode 205)"
    assert connection.closed


async def test_rate_limit_error_response_is_unavailable() -> None:
    reason, connection = await unavailable({"errorCode": 105, "error": "rate limit"})
    assert reason == "rate limited (errorCode 105)"
    assert connection.closed


async def test_rate_limited_handshake_is_unavailable() -> None:
    transport = FakeTransport(TransportRateLimitedError("handshake rate limited"))
    with pytest.raises(TradingRulesUnavailableError, match="rate limited"):
        await provider(transport).get_trading_rules(BTC_ID)


async def test_connect_failure_is_unavailable() -> None:
    transport = FakeTransport(TransportError("OSError"))
    with pytest.raises(TradingRulesUnavailableError, match="connection failed"):
        await provider(transport).get_trading_rules(BTC_ID)


async def test_connect_timeout_is_unavailable() -> None:
    transport = FakeTransport(None)
    with pytest.raises(TradingRulesUnavailableError, match="connect timed out"):
        await provider(transport, connect_timeout=0.01).get_trading_rules(BTC_ID)


class LateTransport(FakeTransport):
    """Models the race where a connection completes just as the connect is cancelled."""

    async def connect(self, url: str) -> FakeConnection:
        assert isinstance(self.item, FakeConnection)
        self.urls.append(url)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        return self.item


async def test_connection_completing_after_connect_timeout_is_closed() -> None:
    connection = FakeConnection()
    with pytest.raises(TradingRulesUnavailableError, match="connect timed out"):
        await provider(LateTransport(connection), connect_timeout=0.01).get_trading_rules(BTC_ID)
    assert connection.closed
    assert connection.sent == []


async def test_connection_completing_after_cancellation_during_connect_is_closed() -> None:
    connection = FakeConnection()
    transport = LateTransport(connection)
    task = asyncio.create_task(provider(transport).get_trading_rules(BTC_ID))
    while not transport.urls and not task.done():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connection.closed
    assert connection.sent == []


class StubbornTransport(FakeTransport):
    """Ignores every cancellation and only connects once ``release`` is set."""

    def __init__(self, item: FakeConnection) -> None:
        super().__init__(item)
        self.release = asyncio.Event()

    async def connect(self, url: str) -> FakeConnection:
        assert isinstance(self.item, FakeConnection)
        self.urls.append(url)
        while True:
            try:
                await self.release.wait()
                return self.item
            except asyncio.CancelledError:
                continue


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_connection_completing_after_a_second_cancellation_is_closed() -> None:
    connection = FakeConnection()
    transport = StubbornTransport(connection)
    task = asyncio.create_task(provider(transport, connect_timeout=5).get_trading_rules(BTC_ID))
    while not transport.urls:
        await asyncio.sleep(0)
    task.cancel()
    await settle()
    task.cancel()  # arrives while the abandoned connect is being cleaned up
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not connection.closed
    transport.release.set()
    await settle()
    assert connection.closed
    assert connection.sent == []


async def test_connection_completing_after_the_grace_period_is_closed() -> None:
    connection = FakeConnection()
    transport = StubbornTransport(connection)
    with pytest.raises(TradingRulesUnavailableError, match="connect timed out"):
        await provider(transport, connect_timeout=0.01).get_trading_rules(BTC_ID)
    assert not connection.closed
    transport.release.set()
    await settle()
    assert connection.closed
    assert connection.sent == []


async def test_response_timeout_closes_the_connection() -> None:
    connection = FakeConnection()
    with pytest.raises(TradingRulesUnavailableError, match="response timed out"):
        await provider(FakeTransport(connection), response_timeout=0.01).get_trading_rules(BTC_ID)
    assert connection.closed


async def test_lost_connection_is_unavailable_and_closed() -> None:
    reason, connection = await unavailable(TransportClosedError("closed"))
    assert reason == "connection lost"
    assert connection.closed


async def test_cancellation_propagates_and_closes_the_connection() -> None:
    connection = FakeConnection()
    task = asyncio.create_task(provider(FakeTransport(connection)).get_trading_rules(BTC_ID))
    while not connection.sent:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connection.closed


@pytest.mark.parametrize(("connect", "respond"), [(0, 1), (1, 0), (-1, 1)])
async def test_timeouts_must_be_positive(connect: float, respond: float) -> None:
    with pytest.raises(ValueError):
        provider(FakeTransport(None), connect_timeout=connect, response_timeout=respond)
