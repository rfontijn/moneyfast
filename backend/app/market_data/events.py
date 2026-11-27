"""Normalized market-data events published by provider adapters."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.market import DataSourceId, InstrumentId, MarketTrade, OrderBook, Ticker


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


class TradeStreamState(StrEnum):
    LIVE = "live"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class TradeStreamStatusChanged:
    """Completeness of a provider's trade stream for one instrument.

    ``LIVE`` asserts that every trade executed from ``at`` onwards will be
    published until the next ``INTERRUPTED``. ``INTERRUPTED`` means trades
    from ``at`` onwards may be missing. A provider that lost a single trade
    message publishes ``INTERRUPTED`` followed by ``LIVE`` at the same time.
    ``at`` is the local receive clock (UTC).
    """

    instrument_id: InstrumentId
    source: DataSourceId
    state: TradeStreamState
    at: datetime
    reason: str | None = None


MarketDataEvent = TickerReceived | TradeReceived | OrderBookUpdated | TradeStreamStatusChanged
