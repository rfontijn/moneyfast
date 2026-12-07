"""PostgreSQL migration and persistence tests for historical candle backfills."""

import importlib.util
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Table, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.domain.market import Instrument, InstrumentId, MarketType, OHLCVCandle, TimeFrame
from app.infrastructure.persistence.backfill_records import CandleBackfillJobRecord
from app.infrastructure.persistence.backfill_repository import BackfillRepository
from app.infrastructure.persistence.market_records import InstrumentRecord, OHLCVCandleRecord
from app.infrastructure.persistence.market_repository import InstrumentRepository
from app.market_data.candles.backfill import (
    HISTORICAL_SOURCE,
    BackfillRequest,
    BackfillStatus,
)

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


class BackfillMigration(ModuleType):
    def upgrade(self) -> None: ...

    def downgrade(self) -> None: ...


def migration_module() -> BackfillMigration:
    file_path = (
        Path(__file__).parents[1] / "migrations" / "versions" / "0006_candle_backfill_jobs.py"
    )
    spec = importlib.util.spec_from_file_location("candle_backfill_migration", file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("backfill migration module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(BackfillMigration, module)


def apply_migration(connection: Connection, operation: Callable[[], None]) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        operation()


@pytest_asyncio.fixture
async def backfill_database() -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], AsyncEngine, BackfillMigration]
]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_backfill_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}},
    )
    migration = migration_module()
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: cast(Table, InstrumentRecord.__table__).create(sync)
            )
            await connection.run_sync(
                lambda sync: cast(Table, OHLCVCandleRecord.__table__).create(sync)
            )
            await connection.run_sync(lambda sync: apply_migration(sync, migration.upgrade))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session, session.begin():
            await InstrumentRepository(session).add(
                Instrument(
                    id=InstrumentId(UUID("00000000-0000-4000-8000-000000000023")),
                    symbol="BTC-EUR",
                    base_asset="BTC",
                    quote_asset="EUR",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            )
        yield sessions, engine, migration
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


def candle(instrument_id: InstrumentId, close: str = "101") -> OHLCVCandle:
    return OHLCVCandle(
        instrument_id=instrument_id,
        timeframe=TimeFrame.M1,
        open_time=T0,
        close_time=T0 + timedelta(minutes=1),
        open=Decimal("100"),
        high=Decimal("102"),
        low=Decimal("99"),
        close=Decimal(close),
        volume=Decimal("2.5"),
        is_final=True,
        source=HISTORICAL_SOURCE,
    )


async def test_backfill_migration_repository_atomic_counts_and_first_writer_wins(
    backfill_database: tuple[async_sessionmaker[AsyncSession], AsyncEngine, BackfillMigration],
) -> None:
    sessions, engine, migration = backfill_database
    repository = BackfillRepository(sessions)
    instrument_id = InstrumentId(UUID("00000000-0000-4000-8000-000000000023"))
    request = BackfillRequest(
        job_id=uuid4(),
        market="BTC-EUR",
        instrument_id=instrument_id,
        timeframe=TimeFrame.M1,
        range_start=T0,
        range_end=T0 + timedelta(minutes=1),
        requested_by="postgres-test",
    )

    created = await repository.create(request, T0)
    running = await repository.mark_running(created.id, T0)
    saved = await repository.save_window(
        created.id,
        (candle(instrument_id), candle(instrument_id, close="100.5")),
        cursor=request.range_end,
        fetched=2,
        rejected=0,
        out_of_window=0,
    )
    finished = await repository.finish(
        created.id,
        status=BackfillStatus.SUCCEEDED,
        error_code=None,
        finished_at=request.range_end,
    )

    assert running.status is BackfillStatus.RUNNING
    assert (saved.cursor, saved.inserted_count, saved.duplicate_count) == (
        request.range_end,
        1,
        1,
    )
    assert saved.fetched_count == 2
    assert finished.status is BackfillStatus.SUCCEEDED
    assert (await repository.get(created.id)) == finished
    assert (await repository.list_recent(10)) == (finished,)

    async with sessions() as session:
        stored = await session.scalar(
            select(OHLCVCandleRecord).where(
                OHLCVCandleRecord.instrument_id == instrument_id,
                OHLCVCandleRecord.timeframe == TimeFrame.M1.value,
                OHLCVCandleRecord.open_time == T0,
                OHLCVCandleRecord.source == HISTORICAL_SOURCE,
            )
        )
        job_record = await session.get(CandleBackfillJobRecord, created.id)
    assert stored is not None and stored.close_price == Decimal("101")
    assert job_record is not None and job_record.status == BackfillStatus.SUCCEEDED.value

    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: apply_migration(sync, migration.downgrade))
        table_names = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
    assert "candle_backfill_jobs" not in table_names
