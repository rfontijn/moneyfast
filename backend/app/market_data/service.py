"""Owns the event bus and the lifecycle of configured market-data providers."""

import logging
from collections.abc import Sequence
from datetime import timedelta

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.status import CandleAggregationStatus
from app.market_data.provider import MarketDataProvider
from app.market_data.status import ProviderStatus

logger = logging.getLogger(__name__)


class MarketDataService:
    def __init__(
        self,
        bus: MarketDataEventBus,
        providers: Sequence[MarketDataProvider],
        candles: CandleAggregationService | None = None,
    ) -> None:
        self.bus = bus
        self._providers = tuple(providers)
        self.candles = candles

    @property
    def providers(self) -> tuple[MarketDataProvider, ...]:
        return self._providers

    async def start(self) -> None:
        # Consumers subscribe before providers publish, so no early trade is missed.
        await self.start_aggregation()
        await self.start_providers()

    async def stop(self) -> None:
        try:
            await self.stop_providers()
        except Exception:
            pass
        try:
            if self.candles is not None:
                await self.candles.stop()
                if self.candles.writer.pending:
                    raise RuntimeError("finalized candle flush incomplete")
        except Exception as exc:
            logger.error(
                "Candle aggregation failed to stop cleanly",
                extra={"event": "candles.stop_failed", "error_type": type(exc).__name__},
            )

    async def start_providers(self) -> None:
        for provider in self._providers:
            await provider.start()

    async def stop_providers(self) -> None:
        failures: list[str] = []
        for provider in reversed(self._providers):
            try:
                await provider.stop()
            except Exception as exc:
                failures.append(type(exc).__name__)
                logger.error(
                    "Market-data provider failed to stop cleanly",
                    extra={
                        "event": "market_data.provider_stop_failed",
                        "provider": provider.source,
                        "error_type": type(exc).__name__,
                    },
                )
        if failures:
            raise RuntimeError("market-data provider stop failed")

    async def start_aggregation(self) -> None:
        # Subscribe before providers publish, so no early trade is missed.
        if self.candles is not None:
            await self.candles.start()

    async def stop_aggregation(self) -> None:
        # A runtime pause does not infer coverage during the period with no subscriber.
        if self.candles is not None:
            await self.candles.pause()
            if self.candles.writer.pending:
                raise RuntimeError("finalized candle flush incomplete")

    def statuses(self) -> tuple[ProviderStatus, ...]:
        return tuple(provider.status() for provider in self._providers)

    def candle_status(self) -> CandleAggregationStatus | None:
        return None if self.candles is None else self.candles.status()


def create_market_data_service(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> MarketDataService:
    bus = MarketDataEventBus()
    providers: list[MarketDataProvider] = []
    if settings.bitvavo_enabled:
        from app.market_data.providers.bitvavo import create_bitvavo_adapter

        providers.append(create_bitvavo_adapter(settings, session_factory, bus))
    candles = None
    if settings.candle_aggregation_enabled:
        from app.market_data.candles.aggregator import CandleAggregator
        from app.market_data.candles.writer import CandleWriter, SqlCandleStore

        candles = CandleAggregationService(
            bus,
            CandleAggregator(
                settings.candle_timeframes,
                timedelta(seconds=settings.candle_allowed_lateness_seconds),
            ),
            CandleWriter(
                SqlCandleStore(session_factory),
                batch_size=settings.candle_persistence_batch_size,
                flush_interval=timedelta(seconds=settings.candle_flush_interval_seconds),
            ),
        )
    return MarketDataService(bus, providers, candles)


def get_market_data_service(request: Request) -> MarketDataService:
    service: MarketDataService = request.app.state.market_data
    return service
