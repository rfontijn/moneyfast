"""Bitvavo public market data (no credentials, no account channels)."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.market_data.bus import MarketDataPublisher
from app.market_data.instrument_resolver import (
    RepositoryInstrumentResolver,
    RepositoryProviderMappingLookup,
)
from app.market_data.providers.bitvavo.adapter import (
    BitvavoAdapterConfig,
    BitvavoMarketDataAdapter,
)
from app.market_data.providers.bitvavo.historical import BitvavoHistoricalCandleProvider
from app.market_data.providers.bitvavo.trading_rules import BitvavoTradingRulesProvider
from app.market_data.transport import WebsocketsTransport


def create_bitvavo_adapter(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    publisher: MarketDataPublisher,
) -> BitvavoMarketDataAdapter:
    return BitvavoMarketDataAdapter(
        BitvavoAdapterConfig.from_settings(settings),
        transport=WebsocketsTransport(open_timeout=settings.bitvavo_connect_timeout_seconds),
        resolver=RepositoryInstrumentResolver(session_factory),
        publisher=publisher,
    )


def create_bitvavo_trading_rules_provider(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    response_timeout_seconds: float = 10,
) -> BitvavoTradingRulesProvider:
    """Public market rules on request; no credentials and no background task."""
    return BitvavoTradingRulesProvider(
        url=settings.bitvavo_ws_url,
        transport=WebsocketsTransport(open_timeout=settings.bitvavo_connect_timeout_seconds),
        mappings=RepositoryProviderMappingLookup(session_factory),
        connect_timeout=settings.bitvavo_connect_timeout_seconds,
        response_timeout=response_timeout_seconds,
    )


def create_bitvavo_historical_candle_provider(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    response_timeout_seconds: float = 10,
) -> BitvavoHistoricalCandleProvider:
    """Public historical candles; no credentials and no background task."""
    return BitvavoHistoricalCandleProvider(
        url=settings.bitvavo_ws_url,
        transport=WebsocketsTransport(open_timeout=settings.bitvavo_connect_timeout_seconds),
        mappings=RepositoryProviderMappingLookup(session_factory),
        connect_timeout=settings.bitvavo_connect_timeout_seconds,
        response_timeout=response_timeout_seconds,
    )


__all__ = [
    "BitvavoAdapterConfig",
    "BitvavoMarketDataAdapter",
    "BitvavoHistoricalCandleProvider",
    "BitvavoTradingRulesProvider",
    "create_bitvavo_adapter",
    "create_bitvavo_historical_candle_provider",
    "create_bitvavo_trading_rules_provider",
]
