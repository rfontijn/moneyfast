"""Persistence tests. Database tests need TEST_DATABASE_URL (postgresql+asyncpg://...).

Each test uses a temporary schema that is dropped afterwards.
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import (
    Instrument,
    InstrumentId,
    MarketType,
    OHLCVCandle,
    ProviderInstrumentMapping,
    TimeFrame,
)
from app.infrastructure.database import Base
from app.infrastructure.persistence import CandleRepository, InstrumentRepository
from app.infrastructure.persistence.market_records import exact_numeric
from app.market_data.instrument_resolver import RepositoryInstrumentResolver

INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
OPEN_TIME = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


def make_instrument(**overrides: Any) -> Instrument:
    values: dict[str, Any] = {
        "id": INSTRUMENT_ID,
        "symbol": "BTC-EUR",
        "base_asset": "BTC",
        "quote_asset": "EUR",
        "market_type": MarketType.CRYPTO_SPOT,
    }
    return Instrument(**(values | overrides))


def make_candle(minute: int = 0, **overrides: Any) -> OHLCVCandle:
    open_time = OPEN_TIME + timedelta(minutes=minute)
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "timeframe": TimeFrame.M1,
        "open_time": open_time,
        "close_time": open_time + timedelta(minutes=1),
        "open": Decimal("100.10"),
        "high": Decimal("101.00"),
        "low": Decimal("99.50"),
        "close": Decimal("100.80"),
        "volume": Decimal("12.345"),
        "is_final": True,
        "source": "test-source",
    }
    return OHLCVCandle(**(values | overrides))


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


@pytest_asyncio.fixture
async def instrument(session: AsyncSession) -> Instrument:
    instrument = make_instrument()
    await InstrumentRepository(session).add(instrument)
    return instrument


class TestExactNumeric:
    @pytest.mark.parametrize(
        "value",
        [
            "0",
            "0E-30",
            "0.000000000000000001",
            "99999999999999999999.999999999999999999",
            "1.2300000000000000000000",
            "1E+19",
        ],
    )
    def test_accepts_representable_values(self, value: str) -> None:
        assert exact_numeric(Decimal(value), "price") == Decimal(value)

    @pytest.mark.parametrize("value", ["0.0000000000000000001", "1E+20", "1.0000000000000000001"])
    def test_rejects_values_that_would_round_or_overflow(self, value: str) -> None:
        with pytest.raises(ValueError, match="without rounding"):
            exact_numeric(Decimal(value), "price")


@pytest.mark.asyncio
class TestInstrumentPersistence:
    async def test_round_trip(self, session: AsyncSession, instrument: Instrument) -> None:
        session.expunge_all()
        assert await InstrumentRepository(session).get(instrument.id) == instrument

    async def test_symbol_is_unique_per_market_type(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        repository = InstrumentRepository(session)
        await repository.add(make_instrument(id=uuid4(), market_type=MarketType.STOCK))
        with pytest.raises(IntegrityError):
            await repository.add(make_instrument(id=uuid4()))

    async def test_provider_mapping_lookup(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        repository = InstrumentRepository(session)
        mapping = ProviderInstrumentMapping(
            instrument_id=instrument.id, source="test-source", external_id="btc_eur"
        )
        await repository.add_provider_mapping(mapping)
        assert await repository.get_by_provider_id("test-source", "btc_eur") == instrument
        assert await repository.get_by_provider_id("other-source", "btc_eur") is None
        assert await repository.get_provider_mapping(instrument.id, "test-source") == mapping
        assert await repository.get_provider_mapping(instrument.id, "other-source") is None

    async def test_market_data_resolver_uses_explicit_mappings_only(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        repository = InstrumentRepository(session)
        await repository.add_provider_mapping(
            ProviderInstrumentMapping(
                instrument_id=instrument.id, source="bitvavo", external_id="ETH-EUR"
            )
        )

        @asynccontextmanager
        async def shared_session() -> AsyncIterator[AsyncSession]:
            yield session

        factory = cast(async_sessionmaker[AsyncSession], shared_session)
        resolved = await RepositoryInstrumentResolver(factory).resolve(
            "bitvavo", ("ETH-EUR", "BTC-EUR")
        )

        assert resolved.instruments == {"ETH-EUR": instrument}
        # The instrument's symbol is BTC-EUR, but without a mapping it must not match.
        assert resolved.unknown == ("BTC-EUR",)


@pytest.mark.asyncio
class TestCandlePersistence:
    async def test_round_trip_preserves_values_and_utc(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        candles = [make_candle(2), make_candle(0), make_candle(1)]
        repository = CandleRepository(session)
        assert (await repository.add_finalized(candles)).inserted == 3

        stored = await repository.list_range(
            instrument.id, TimeFrame.M1, "test-source", OPEN_TIME, OPEN_TIME + timedelta(minutes=2)
        )
        assert stored == [make_candle(0), make_candle(1)]
        assert all(candle.open_time.utcoffset() == timedelta(0) for candle in stored)

    async def test_duplicates_are_ignored_and_first_write_wins(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        repository = CandleRepository(session)
        first = await repository.add_finalized([make_candle(0), make_candle(0), make_candle(1)])
        assert (first.inserted, first.duplicates) == (2, 1)

        second = await repository.add_finalized(
            [make_candle(0, close=Decimal("100.90")), make_candle(2)]
        )
        assert (second.inserted, second.duplicates) == (1, 1)
        stored = await repository.list_range(
            instrument.id, TimeFrame.M1, "test-source", OPEN_TIME, OPEN_TIME + timedelta(hours=1)
        )
        assert [candle.close for candle in stored] == [Decimal("100.80")] * 3

    async def test_same_open_time_is_distinct_per_timeframe_and_source(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        result = await CandleRepository(session).add_finalized(
            [
                make_candle(0),
                make_candle(0, source="other-source"),
                make_candle(0, timeframe=TimeFrame.M5, close_time=OPEN_TIME + timedelta(minutes=5)),
            ]
        )
        assert result.inserted == 3

    async def test_preserves_full_decimal_precision(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        price = Decimal("0.000000000000000001")
        volume = Decimal("99999999999999999999.999999999999999999")
        candle = make_candle(open=price, high=price, low=price, close=price, volume=volume)
        repository = CandleRepository(session)
        await repository.add_finalized([candle])

        (stored,) = await repository.list_range(
            instrument.id, TimeFrame.M1, "test-source", OPEN_TIME, OPEN_TIME + timedelta(minutes=1)
        )
        assert stored.low == price
        assert str(stored.volume) == "99999999999999999999.999999999999999999"

    async def test_rejects_values_that_would_be_rounded(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        with pytest.raises(ValueError, match="without rounding"):
            await CandleRepository(session).add_finalized(
                [make_candle(volume=Decimal("1.0000000000000000001"))]
            )

    async def test_rejects_open_candles(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        with pytest.raises(ValueError, match="finalized"):
            await CandleRepository(session).add_finalized([make_candle(is_final=False)])

    async def test_requires_known_instrument(self, session: AsyncSession) -> None:
        with pytest.raises(IntegrityError):
            await CandleRepository(session).add_finalized([make_candle()])

    async def test_database_enforces_price_range(
        self, session: AsyncSession, instrument: Instrument
    ) -> None:
        with pytest.raises(IntegrityError, match="ck_ohlcv_candles_price_range"):
            await session.execute(
                text(
                    "INSERT INTO ohlcv_candles (instrument_id, timeframe, open_time, open_price,"
                    " high_price, low_price, close_price, volume, source) VALUES (:id, '1m',"
                    " :t, 100, 99, 98, 100, 1, 'test-source')"
                ),
                {"id": instrument.id, "t": OPEN_TIME},
            )
