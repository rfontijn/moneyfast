"""Pure conversion of Bitvavo wire messages into generic domain models."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, Inexact, localcontext

from app.domain.market import (
    InstrumentId,
    MarketTrade,
    OrderBook,
    OrderBookLevel,
    Ticker,
    TradeSide,
)
from app.market_data.providers.bitvavo.messages import Ticker24hData, TradeMessage
from app.market_data.providers.bitvavo.order_book import BookView

SOURCE = "bitvavo"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def from_epoch_ms(value: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=value)


def from_epoch_ns(value: int) -> datetime:
    # Python datetimes resolve microseconds: nanoseconds are truncated, never rounded via float.
    return _EPOCH + timedelta(microseconds=value // 1000)


def exact_difference(minuend: Decimal, subtrahend: Decimal) -> Decimal | None:
    with localcontext() as context:
        context.prec = 100
        context.traps[Inexact] = True
        try:
            return minuend - subtrahend
        except Inexact:
            return None


class IncompleteTickerError(ValueError):
    pass


def to_ticker(data: Ticker24hData, instrument_id: InstrumentId) -> Ticker:
    """Map a ``ticker24h`` entry; raises IncompleteTickerError if last or volume is absent."""
    if data.last is None or data.volume is None:
        raise IncompleteTickerError("ticker24h without last price or volume")
    change = None if data.open is None else exact_difference(data.last, data.open)
    return Ticker(
        instrument_id=instrument_id,
        last_price=data.last,
        best_bid=data.bid,
        best_ask=data.ask,
        volume_24h=data.volume,
        price_change_24h=change,
        timestamp=from_epoch_ms(data.timestamp),
        source=SOURCE,
    )


def trade_timestamp(message: TradeMessage) -> datetime:
    if message.timestampNs is not None:
        return from_epoch_ns(message.timestampNs)
    return from_epoch_ms(message.timestamp)


def to_trade(message: TradeMessage, instrument_id: InstrumentId) -> MarketTrade:
    return MarketTrade(
        instrument_id=instrument_id,
        trade_id=message.id,
        price=message.price,
        quantity=message.amount,
        timestamp=trade_timestamp(message),
        side=None if message.side is None else TradeSide(message.side),
        source=SOURCE,
    )


def to_order_book(view: BookView, instrument_id: InstrumentId) -> OrderBook:
    return OrderBook(
        instrument_id=instrument_id,
        timestamp=from_epoch_ns(view.timestamp_ns),
        bids=tuple(OrderBookLevel(price=p, quantity=q) for p, q in view.bids),
        asks=tuple(OrderBookLevel(price=p, quantity=q) for p, q in view.asks),
        source=SOURCE,
    )
