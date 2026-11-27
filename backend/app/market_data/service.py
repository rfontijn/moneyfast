"""Owns the event bus and the lifecycle of configured market-data providers."""

import logging
from collections.abc import Sequence

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.market_data.bus import MarketDataEventBus
from app.market_data.provider import MarketDataProvider
from app.market_data.status import ProviderStatus

logger = logging.getLogger(__name__)


class MarketDataService:
    def __init__(self, bus: MarketDataEventBus, providers: Sequence[MarketDataProvider]) -> None:
        self.bus = bus
        self._providers = tuple(providers)

    @property
    def providers(self) -> tuple[MarketDataProvider, ...]:
        return self._providers

    async def start(self) -> None:
        for provider in self._providers:
            await provider.start()

    async def stop(self) -> None:
        for provider in reversed(self._providers):
            try:
                await provider.stop()
            except Exception as exc:
                logger.error(
                    "Market-data provider failed to stop cleanly",
                    extra={
                        "event": "market_data.provider_stop_failed",
                        "provider": provider.source,
                        "error_type": type(exc).__name__,
                    },
                )

    def statuses(self) -> tuple[ProviderStatus, ...]:
        return tuple(provider.status() for provider in self._providers)


def create_market_data_service(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> MarketDataService:
    bus = MarketDataEventBus()
    providers: list[MarketDataProvider] = []
    if settings.bitvavo_enabled:
        from app.market_data.providers.bitvavo import create_bitvavo_adapter

        providers.append(create_bitvavo_adapter(settings, session_factory, bus))
    return MarketDataService(bus, providers)


def get_market_data_service(request: Request) -> MarketDataService:
    service: MarketDataService = request.app.state.market_data
    return service
