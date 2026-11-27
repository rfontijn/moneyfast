"""PostgreSQL tests for candle persistence. Need TEST_DATABASE_URL (postgresql+asyncpg://...)."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import (
    Instrument,
    InstrumentId,
    MarketTrade,
    MarketType,
    OHLCVCandle,
    TimeFrame,
)
from app.infrastructure.database import Base
from app.infrastructure.persistence import CandleRepository, InstrumentRepository
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.writer import CandleWriter, SqlCandleStore
from app.market_data.events import TradeReceived, TradeStreamState, TradeStreamStatusChanged

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
UNKNOWN = InstrumentId(UUID("00000000-0000-4000-8000-0000000000ff"))
SOURCE = "test-source"


def make_candle(minute: int = 0, **overrides: Any) -> OHLCVCandle:
    open_time = T0 + timedelta(minutes=minute)
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": TimeFrame.M1,
        "open_time": open_time,
        "close_time": open_time + timedelta(minutes=1),
        "open": Decimal("100.10"),
        "high": Decimal("101.00"),
        "low": Decimal("99.50"),
        "close": Decimal("100.80"),
        "volume": Decimal("12.345000000000000001"),
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await InstrumentRepository(session).add(
                Instrument(
                    id=BTC,
                    symbol="BTC-EUR",
                    base_asset="BTC",
                    quote_asset="EUR",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            )
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def stored(
    sessions: async_sessionmaker[AsyncSession], timeframe: TimeFrame = TimeFrame.M1
) -> list[OHLCVCandle]:
    async with sessions() as session:
        return await CandleRepository(session).list_range(
            BTC, timeframe, SOURCE, T0, T0 + timedelta(days=1)
        )


def make_writer(sessions: async_sessionmaker[AsyncSession], batch_size: int = 10) -> CandleWriter:
    return CandleWriter(
        SqlCandleStore(sessions), batch_size=batch_size, flush_interval=timedelta(seconds=5)
    )


async def test_finalized_candles_are_persisted_exactly(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    writer = make_writer(sessions, batch_size=2)
    candles = [make_candle(minute) for minute in range(3)]
    for candle in candles:
        writer.enqueue(candle, T0)

    await writer.flush(T0)
    assert writer.pending == 1  # one full batch written, remainder waits for the interval
    await writer.flush(T0, force=True)

    assert await stored(sessions) == candles
    assert writer.persisted == 3


async def test_duplicate_writes_keep_the_first_candle(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    writer = make_writer(sessions)
    first = make_candle(0)
    writer.enqueue(first, T0)
    await writer.flush(T0, force=True)

    writer.enqueue(make_candle(0, close=Decimal("100.90")), T0)
    writer.enqueue(make_candle(1), T0)
    await writer.flush(T0, force=True)

    assert (writer.persisted, writer.duplicates) == (2, 1)
    assert (await stored(sessions))[0] == first


async def test_rejected_candle_does_not_lose_the_rest_of_the_batch(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    writer = make_writer(sessions)
    writer.enqueue(make_candle(0), T0)
    writer.enqueue(make_candle(1, instrument_id=UNKNOWN), T0)  # foreign-key violation
    writer.enqueue(make_candle(2), T0)

    await writer.flush(T0, force=True)

    assert [c.open_time for c in await stored(sessions)] == [T0, T0 + timedelta(minutes=2)]
    assert (writer.persisted, writer.rejected, writer.pending) == (2, 1, 0)
    assert writer.last_error == "IntegrityError"


async def test_trades_become_rows_end_to_end(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    now = [T0]
    bus = MarketDataEventBus()
    service = CandleAggregationService(
        bus,
        CandleAggregator((TimeFrame.M1, TimeFrame.M5), timedelta(seconds=5)),
        make_writer(sessions),
        clock=lambda: now[0],
    )
    service.subscribe()
    bus.publish(TradeStreamStatusChanged(BTC, SOURCE, TradeStreamState.LIVE, T0, "subscribed"))
    prices = ["100.5", "102.25", "99.75", "101"]
    for index, price in enumerate(prices):
        trade = MarketTrade(
            instrument_id=BTC,
            trade_id=f"t{index}",
            price=Decimal(price),
            quantity=Decimal("0.00000001"),
            timestamp=T0 + timedelta(seconds=70 * index + 1),
            source=SOURCE,
        )
        bus.publish(TradeReceived(trade=trade, received_at=trade.timestamp))
        bus.publish(TradeReceived(trade=trade, received_at=trade.timestamp))  # duplicate

    now[0] = T0 + timedelta(minutes=5, seconds=5)
    await service.stop()

    minutes = await stored(sessions)
    (five,) = await stored(sessions, TimeFrame.M5)
    assert [c.open_time.minute for c in minutes] == [0, 1, 2, 3]
    assert all(c.volume == Decimal("0.00000001") for c in minutes)
    assert (five.open, five.high, five.low, five.close, five.volume) == (
        Decimal("100.5"),
        Decimal("102.25"),
        Decimal("99.75"),
        Decimal("101"),
        Decimal("0.00000004"),
    )
