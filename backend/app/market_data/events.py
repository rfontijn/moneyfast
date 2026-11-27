"""Normalized market-data events published by provider adapters."""

from dataclasses import dataclass
from datetime import datetime

from app.domain.market import MarketTrade, OrderBook, Ticker


@dataclass(frozen=True, slots=True)
class TickerReceived:
    ticker: Ticker
    received_at: datetime


@dataclass(frozen=True, slots=True)
class TradeReceived:
    trade: MarketTrade
    received_at: datetime


@dataclass(frozen=True, slots=True)
class OrderBookUpdated:
    """A validated, synchronized top-of-book snapshot.

    ``sequence`` is the provider's book sequence number when it has one; it is
    only comparable between events of the same instrument and source.
    """

    order_book: OrderBook
    received_at: datetime
    sequence: int | None = None


MarketDataEvent = TickerReceived | TradeReceived | OrderBookUpdated
