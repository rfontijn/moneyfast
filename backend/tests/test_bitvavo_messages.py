import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.domain.market import InstrumentId, TradeSide
from app.market_data.providers.bitvavo.mapping import (
    IncompleteTickerError,
    exact_difference,
    from_epoch_ms,
    from_epoch_ns,
    to_ticker,
    to_trade,
)
from app.market_data.providers.bitvavo.messages import (
    BitvavoMessageError,
    BookSnapshotMessage,
    BookUpdateMessage,
    ErrorMessage,
    SubscribedMessage,
    Ticker24hData,
    Ticker24hMessage,
    TradeMessage,
    UnknownMessage,
    parse_message,
)

INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
T0_MS = 1767607200000  # 2026-01-05T10:00:00Z
TICKER_DATA = {
    "market": "BTC-EUR",
    "timestamp": T0_MS,
    "open": "55000.10",
    "high": "56100",
    "low": "54900",
    "last": "56024.35",
    "volume": "123.45678901",
    "volumeQuote": "6900000.12",
    "bid": "56024.30",
    "bidSize": "0.5",
    "ask": "56024.40",
    "askSize": "0.25",
}
TRADE = {
    "event": "trade",
    "id": "00000000-0000-0431-0000-000003a29f3f",
    "amount": "0.00089015",
    "price": "56024",
    "timestamp": T0_MS,
    "timestampNs": T0_MS * 1_000_000 + 123_456_789,
    "market": "BTC-EUR",
    "side": "sell",
}


def dumps(payload: object) -> str:
    return json.dumps(payload)


@pytest.mark.parametrize("data", [[TICKER_DATA], TICKER_DATA])
def test_ticker24h_accepts_array_and_documented_object(data: object) -> None:
    message = parse_message(dumps({"event": "ticker24h", "data": data}))

    assert isinstance(message, Ticker24hMessage)
    (entry,) = message.data
    assert entry.last == Decimal("56024.35")
    assert entry.volume == Decimal("123.45678901")


def test_ticker_maps_to_domain_with_exact_price_change() -> None:
    entry = Ticker24hData.model_validate(TICKER_DATA)

    ticker = to_ticker(entry, INSTRUMENT_ID)

    assert ticker.last_price == Decimal("56024.35")
    assert ticker.best_bid == Decimal("56024.30")
    assert ticker.best_ask == Decimal("56024.40")
    assert ticker.volume_24h == Decimal("123.45678901")
    assert ticker.price_change_24h == Decimal("1024.25")
    assert ticker.timestamp == datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
    assert ticker.source == "bitvavo"


def test_ticker_without_open_has_no_price_change_and_null_fields_are_allowed() -> None:
    data = TICKER_DATA | {"open": None, "bid": None, "ask": None, "bidSize": None}
    message = parse_message(dumps({"event": "ticker24h", "data": [data]}))
    assert isinstance(message, Ticker24hMessage)

    ticker = to_ticker(message.data[0], INSTRUMENT_ID)

    assert ticker.price_change_24h is None
    assert ticker.best_bid is None and ticker.best_ask is None


def test_ticker_without_last_price_is_incomplete() -> None:
    entry = Ticker24hData.model_validate(TICKER_DATA | {"last": None})

    with pytest.raises(IncompleteTickerError):
        to_ticker(entry, INSTRUMENT_ID)


def test_exact_difference_never_rounds() -> None:
    long_value = Decimal("1." + "1" * 40)
    assert exact_difference(long_value, Decimal("0.1")) == Decimal("1.0" + "1" * 39)
    assert exact_difference(Decimal("1" + "0" * 100), Decimal("0.5")) is None


def test_trade_maps_with_nanosecond_timestamp_truncated_to_microseconds() -> None:
    message = parse_message(dumps(TRADE))
    assert isinstance(message, TradeMessage)

    trade = to_trade(message, INSTRUMENT_ID)

    assert trade.trade_id == TRADE["id"]
    assert trade.price == Decimal("56024")
    assert trade.quantity == Decimal("0.00089015")
    assert trade.side is TradeSide.SELL
    assert trade.timestamp == datetime(2026, 1, 5, 10, 0, 0, 123456, tzinfo=UTC)


def test_trade_falls_back_to_millisecond_timestamp() -> None:
    message = parse_message(dumps({k: v for k, v in TRADE.items() if k != "timestampNs"}))
    assert isinstance(message, TradeMessage)

    assert to_trade(message, INSTRUMENT_ID).timestamp == datetime(2026, 1, 5, 10, tzinfo=UTC)


def test_epoch_conversions_are_utc_aware() -> None:
    assert from_epoch_ms(T0_MS + 1).microsecond == 1000
    assert from_epoch_ns(999).tzinfo is UTC
    assert from_epoch_ns(1_999) == datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=UTC)


def test_book_update_keeps_levels_as_decimals() -> None:
    message = parse_message(
        dumps(
            {
                "event": "book",
                "market": "BTC-EUR",
                "nonce": 42,
                "bids": [["55897.00", "0"], ["55900", "1.5"]],
                "asks": [],
                "timestamp": 1,
            }
        )
    )

    assert isinstance(message, BookUpdateMessage)
    assert message.bids == ((Decimal("55897.00"), Decimal("0")), (Decimal("55900"), Decimal("1.5")))


def test_book_snapshot_response() -> None:
    message = parse_message(
        dumps(
            {
                "action": "getBook",
                "requestId": 7,
                "response": {
                    "market": "BTC-EUR",
                    "nonce": 10,
                    "bids": [["100", "1"]],
                    "asks": [["101", "2"]],
                    "timestamp": 5,
                },
            }
        )
    )

    assert isinstance(message, BookSnapshotMessage)
    assert message.requestId == 7
    assert message.response.nonce == 10


@pytest.mark.parametrize("event", ["subscribed", "book"])
def test_subscription_confirmation(event: str) -> None:
    message = parse_message(
        dumps({"event": event, "subscriptions": {"ticker24h": ["BTC-EUR"], "book": ["BTC-EUR"]}})
    )

    assert isinstance(message, SubscribedMessage)
    assert message.subscriptions["book"] == ("BTC-EUR",)


@pytest.mark.parametrize(
    ("payload", "action", "market", "request_id"),
    [
        ({"action": "subscribe", "errorCode": 205, "error": "invalid"}, "subscribe", None, None),
        (
            {"action": "getBook", "requestId": 8, "market": "X-Y", "errorCode": 205, "error": "e"},
            "getBook",
            "X-Y",
            8,
        ),
        ({"errorCode": 102, "error": "Invalid JSON."}, None, None, None),
        ({"event": "error", "errorCode": 105, "error": "Rate limit"}, None, None, None),
    ],
)
def test_error_shapes(
    payload: dict[str, object], action: str | None, market: str | None, request_id: int | None
) -> None:
    message = parse_message(dumps(payload))

    assert isinstance(message, ErrorMessage)
    assert (message.action, message.market, message.request_id) == (action, market, request_id)
    assert message.code == payload["errorCode"]


def test_long_error_text_is_truncated() -> None:
    message = parse_message(dumps({"errorCode": 1, "error": "x" * 5000}))

    assert isinstance(message, ErrorMessage)
    assert len(message.text) == 200


@pytest.mark.parametrize(
    "text",
    ["not json", "[1, 2]", '"text"', '{"event": "error"}', '{"errorCode": "105"}'],
)
def test_malformed_messages_raise_safe_error(text: str) -> None:
    with pytest.raises(BitvavoMessageError):
        parse_message(text)


@pytest.mark.parametrize(
    "price", [56024.5, 56024, "abc", "1e5", "NaN", "Infinity", "", " 1", "1.", True, None]
)
def test_invalid_numeric_values_are_rejected(price: object) -> None:
    with pytest.raises(BitvavoMessageError) as error:
        parse_message(dumps(TRADE | {"price": price}))

    assert "price" in error.value.reason
    assert "56024" not in error.value.reason  # input values are never echoed


@pytest.mark.parametrize("field", ["timestamp", "nonce"])
def test_book_rejects_non_integer_sequence_fields(field: str) -> None:
    payload = {"event": "book", "market": "BTC-EUR", "nonce": 1, "timestamp": 1}
    with pytest.raises(BitvavoMessageError):
        parse_message(dumps(payload | {"bids": [], "asks": [], field: "1"}))


def test_book_rejects_malformed_level() -> None:
    payload = {"event": "book", "market": "BTC-EUR", "nonce": 1, "timestamp": 1, "asks": []}
    with pytest.raises(BitvavoMessageError):
        parse_message(dumps(payload | {"bids": [["100"]]}))


def test_unknown_messages_are_reported_by_kind() -> None:
    assert parse_message(dumps({"event": "candle"})) == UnknownMessage(kind="candle")
    assert parse_message(dumps({"action": "authenticate"})) == UnknownMessage(kind="authenticate")
    assert parse_message("{}") == UnknownMessage(kind="unknown")
