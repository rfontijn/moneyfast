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
from app.domain.market.step_rounding import (
    InvalidTradingValueError,
    MissingTradingRuleError,
    RoundingDirection,
    TradingRuleError,
    meets_minimum_base_quantity,
    meets_minimum_quote_notional,
    round_price,
    round_quantity_down,
    round_to_step,
)
from app.domain.market.timeframe import TimeFrame
from app.domain.market.trading_rules import (
    FeeRate,
    FeeRateOrigin,
    FeeRates,
    MarketStatus,
    TradingRules,
)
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
    "FeeRate",
    "FeeRateOrigin",
    "FeeRates",
    "Instrument",
    "InstrumentId",
    "InvalidTradingValueError",
    "MarketStatus",
    "MarketTrade",
    "MarketType",
    "MissingTradingRuleError",
    "OHLCVCandle",
    "OrderBook",
    "OrderBookLevel",
    "ProviderInstrumentMapping",
    "RoundingDirection",
    "Ticker",
    "TimeFrame",
    "TradeSide",
    "TradingRuleError",
    "TradingRules",
    "assess_freshness",
    "meets_minimum_base_quantity",
    "meets_minimum_quote_notional",
    "new_instrument_id",
    "round_price",
    "round_quantity_down",
    "round_to_step",
]
