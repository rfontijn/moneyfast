"""Bitvavo public market data (no credentials, no account channels)."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.market_data.bus import MarketDataPublisher
from app.market_data.instrument_resolver import RepositoryInstrumentResolver
from app.market_data.providers.bitvavo.adapter import (
    BitvavoAdapterConfig,
    BitvavoMarketDataAdapter,
)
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


__all__ = ["BitvavoAdapterConfig", "BitvavoMarketDataAdapter", "create_bitvavo_adapter"]
