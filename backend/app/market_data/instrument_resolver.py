"""Resolves provider market identifiers via explicit provider mappings only."""

import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import Instrument, InstrumentId, ProviderInstrumentMapping
from app.infrastructure.persistence import InstrumentRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResolvedMarkets:
    instruments: dict[str, Instrument]
    unknown: tuple[str, ...]


class InstrumentResolver(Protocol):
    async def resolve(self, source: str, external_ids: tuple[str, ...]) -> ResolvedMarkets: ...


class RepositoryInstrumentResolver:
    """Never matches by symbol: a market without a ProviderInstrumentMapping is unknown."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def resolve(self, source: str, external_ids: tuple[str, ...]) -> ResolvedMarkets:
        instruments: dict[str, Instrument] = {}
        unknown: list[str] = []
        async with self._session_factory() as session:
            repository = InstrumentRepository(session)
            for external_id in external_ids:
                instrument = await repository.get_by_provider_id(source, external_id)
                if instrument is None:
                    unknown.append(external_id)
                    logger.warning(
                        "No instrument mapping for provider market; it will not be subscribed",
                        extra={
                            "event": "market_data.unknown_market",
                            "provider": source,
                            "market": external_id,
                        },
                    )
                else:
                    instruments[external_id] = instrument
        return ResolvedMarkets(instruments=instruments, unknown=tuple(unknown))


class ProviderMappingLookup(Protocol):
    """Finds the explicit provider mapping of an instrument; ``None`` when there is none."""

    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None: ...


class RepositoryProviderMappingLookup:
    """Never derives a provider market from a symbol: only stored mappings count."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None:
        async with self._session_factory() as session:
            return await InstrumentRepository(session).get_provider_mapping(instrument_id, source)
