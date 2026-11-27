"""Provider-independent market domain."""

from app.domain.market.instrument import Instrument, ProviderInstrumentMapping
from app.domain.market.market_data import (
    MarketTrade,
    OHLCVCandle,
    OrderBook,
    OrderBookLevel,
    Ticker,
)
from app.domain.market.quality import DataQuality, DataQualityStatus, assess_freshness
from app.domain.market.timeframe import TimeFrame
from app.domain.market.values import (
    DataSourceId,
    InstrumentId,
    MarketType,
    TradeSide,
    new_instrument_id,
)

__all__ = [
    "DataQuality",
    "DataQualityStatus",
    "DataSourceId",
    "Instrument",
    "InstrumentId",
    "MarketTrade",
    "MarketType",
    "OHLCVCandle",
    "OrderBook",
    "OrderBookLevel",
    "ProviderInstrumentMapping",
    "Ticker",
    "TimeFrame",
    "TradeSide",
    "assess_freshness",
    "new_instrument_id",
]
