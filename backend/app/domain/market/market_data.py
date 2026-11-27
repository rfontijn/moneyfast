"""Normalized market-data snapshots and events."""

from typing import Self

from pydantic import model_validator

from app.domain.market.timeframe import TimeFrame
from app.domain.market.values import (
    DataSourceId,
    DomainModel,
    ExternalId,
    FiniteDecimal,
    InstrumentId,
    NonNegativeDecimal,
    PositiveDecimal,
    TradeSide,
    UtcDatetime,
)


class OHLCVCandle(DomainModel):
    """OHLCV candle over ``[open_time, close_time)``; volume is in the base asset."""

    instrument_id: InstrumentId
    timeframe: TimeFrame
    open_time: UtcDatetime
    close_time: UtcDatetime
    open: PositiveDecimal
    high: PositiveDecimal
    low: PositiveDecimal
    close: PositiveDecimal
    volume: NonNegativeDecimal
    is_final: bool
    source: DataSourceId

    @model_validator(mode="after")
    def _validate_candle(self) -> Self:
        if self.open_time.second or self.open_time.microsecond:
            raise ValueError("open_time must fall on a whole minute")
        if self.close_time - self.open_time != self.timeframe.duration:
            raise ValueError("close_time must equal open_time plus the timeframe duration")
        if self.high < self.low:
            raise ValueError("high must be greater than or equal to low")
        if self.high < max(self.open, self.close):
            raise ValueError("high must be greater than or equal to open and close")
        if self.low > min(self.open, self.close):
            raise ValueError("low must be less than or equal to open and close")
        return self


class Ticker(DomainModel):
    instrument_id: InstrumentId
    last_price: PositiveDecimal
    best_bid: PositiveDecimal | None = None
    best_ask: PositiveDecimal | None = None
    volume_24h: NonNegativeDecimal
    price_change_24h: FiniteDecimal | None = None
    timestamp: UtcDatetime
    source: DataSourceId

    @model_validator(mode="after")
    def _validate_quotes(self) -> Self:
        if self.best_bid is not None and self.best_ask is not None:
            if self.best_bid > self.best_ask:
                raise ValueError("best_bid must not exceed best_ask")
        return self


class OrderBookLevel(DomainModel):
    price: PositiveDecimal
    quantity: NonNegativeDecimal


class OrderBook(DomainModel):
    """Order book snapshot; bids are best (highest) first, asks best (lowest) first."""

    instrument_id: InstrumentId
    timestamp: UtcDatetime
    bids: tuple[OrderBookLevel, ...]
    asks: tuple[OrderBookLevel, ...]
    source: DataSourceId

    @model_validator(mode="after")
    def _validate_levels(self) -> Self:
        if any(a.price <= b.price for a, b in zip(self.bids, self.bids[1:], strict=False)):
            raise ValueError("bids must have strictly descending prices")
        if any(a.price >= b.price for a, b in zip(self.asks, self.asks[1:], strict=False)):
            raise ValueError("asks must have strictly ascending prices")
        if self.bids and self.asks and self.bids[0].price > self.asks[0].price:
            raise ValueError("best bid must not exceed best ask")
        return self

    @property
    def best_bid(self) -> OrderBookLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> OrderBookLevel | None:
        return self.asks[0] if self.asks else None


class MarketTrade(DomainModel):
    """Individual executed public trade."""

    instrument_id: InstrumentId
    trade_id: ExternalId | None = None
    price: PositiveDecimal
    quantity: PositiveDecimal
    timestamp: UtcDatetime
    side: TradeSide | None = None
    source: DataSourceId
