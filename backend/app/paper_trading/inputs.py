"""Read-only, provider-independent inputs for the operator paper API."""

from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import (
    DataSourceId,
    FeeRates,
    Instrument,
    InstrumentId,
    ProviderInstrumentMapping,
    Ticker,
    TimeFrame,
)
from app.domain.market.values import DomainModel, UtcDatetime
from app.infrastructure.persistence.market_repository import InstrumentRepository
from app.infrastructure.persistence.signal_repository import SignalRepository
from app.signals.models import Signal
from app.strategies.models import StrategyId

ServerClock = Callable[[], datetime]


class SignalKey(DomainModel):
    model_config = ConfigDict(frozen=True, strict=False, extra="forbid")

    instrument_id: InstrumentId
    source: DataSourceId
    timeframe: TimeFrame
    candle_open_time: UtcDatetime
    strategy_id: StrategyId
    strategy_version: str

    @classmethod
    def of(cls, signal: Signal) -> "SignalKey":
        return cls(
            instrument_id=signal.instrument_id,
            source=signal.source,
            timeframe=signal.timeframe,
            candle_open_time=signal.candle_open_time,
            strategy_id=signal.strategy_id,
            strategy_version=signal.strategy_version,
        )


class PaperInputsUnavailableError(Exception):
    """No trustworthy observation is available; no trading decision was made."""


class AccountFeeSnapshot(DomainModel):
    """Fees bound to the exact market queried on the authenticated account."""

    mapping: ProviderInstrumentMapping
    rates: FeeRates


class QuoteProvider(Protocol):
    async def get_quote(
        self, instrument: Instrument, mapping: ProviderInstrumentMapping
    ) -> Ticker: ...


class AccountFeesProvider(Protocol):
    async def get_account_fees(
        self, mapping: ProviderInstrumentMapping, quote_asset: str
    ) -> AccountFeeSnapshot: ...


class PaperInputStore(Protocol):
    async def get_signal(self, key: SignalKey) -> Signal | None: ...

    async def get_instrument(self, instrument_id: InstrumentId) -> Instrument | None: ...

    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None: ...


class RepositoryPaperInputStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get_signal(self, key: SignalKey) -> Signal | None:
        async with self._sessions() as session:
            return await SignalRepository(session).get_exact(
                key.instrument_id,
                key.source,
                key.timeframe,
                key.candle_open_time,
                key.strategy_id,
                key.strategy_version,
            )

    async def get_instrument(self, instrument_id: InstrumentId) -> Instrument | None:
        async with self._sessions() as session:
            return await InstrumentRepository(session).get(instrument_id)

    async def get_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None:
        async with self._sessions() as session:
            return await InstrumentRepository(session).get_provider_mapping(instrument_id, source)
