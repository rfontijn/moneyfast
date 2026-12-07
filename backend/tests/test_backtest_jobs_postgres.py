"""PostgreSQL migration and JSONB persistence tests for backtest jobs."""

import importlib.util
import os
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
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

from app.backtesting.engine import run_backtest
from app.backtesting.jobs import (
    BACKTEST_SOURCE,
    BacktestJobConflict,
    BacktestJobManager,
    BacktestJobRequest,
    BacktestJobStatus,
)
from app.backtesting.models import BacktestConfig, ExecutionAssumptions
from app.backtesting.report import BacktestPerformanceReport, build_performance_report
from app.domain.market import Instrument, InstrumentId, MarketType, OHLCVCandle
from app.indicators import DEFAULT_INDICATOR_SETTINGS
from app.infrastructure.persistence.backtest_records import BacktestJobRecord
from app.infrastructure.persistence.backtest_repository import BacktestRepository
from app.infrastructure.persistence.market_records import InstrumentRecord, OHLCVCandleRecord
from app.infrastructure.persistence.market_repository import CandleRepository, InstrumentRepository

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000125"))


class Migration(ModuleType):
    def upgrade(self) -> None: ...

    def downgrade(self) -> None: ...


def migration_module(revision: str) -> Migration:
    file_path = Path(__file__).parents[1] / "migrations" / "versions" / f"{revision}.py"
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("backtest migration module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(Migration, module)


def apply_migration(connection: Connection, operation: Callable[[], None]) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        operation()


@pytest_asyncio.fixture
async def backtest_database() -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], AsyncEngine, Migration, Migration]
]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_backtest_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}},
    )
    migration_0006 = migration_module("0006_candle_backfill_jobs")
    migration_0007 = migration_module("0007_backtest_jobs")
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
            await connection.run_sync(lambda sync: apply_migration(sync, migration_0006.upgrade))
            await connection.run_sync(lambda sync: apply_migration(sync, migration_0007.upgrade))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session, session.begin():
            await InstrumentRepository(session).add(
                Instrument(
                    id=INSTRUMENT_ID,
                    symbol="BTC-EUR",
                    base_asset="BTC",
                    quote_asset="EUR",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            )
        yield sessions, engine, migration_0006, migration_0007
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


def request() -> BacktestJobRequest:
    start = T0 + DEFAULT_INDICATOR_SETTINGS.warmup_intervals * timedelta(minutes=1)
    return BacktestJobRequest(
        job_id=uuid4(),
        market="BTC-EUR",
        instrument_id=INSTRUMENT_ID,
        quote_asset="EUR",
        start=start,
        end=start + timedelta(minutes=1),
        starting_cash=Decimal("1000"),
        desired_quantity=Decimal("1"),
        assumptions=ExecutionAssumptions(
            price_step=Decimal("0.01"),
            quantity_step=Decimal("0.001"),
            minimum_base_quantity=Decimal("0.001"),
            minimum_quote_notional=Decimal("5"),
            taker_fee_rate=Decimal("0.001"),
            spread_fraction=Decimal("0.001"),
            slippage_fraction=Decimal("0.001"),
        ),
        requested_by="postgres-test",
    )


def candles(job_request: BacktestJobRequest) -> tuple[OHLCVCandle, ...]:
    config = job_request.config
    start = config.start - (DEFAULT_INDICATOR_SETTINGS.warmup_intervals * config.timeframe.duration)
    count = (config.end - start) // config.timeframe.duration
    return tuple(
        OHLCVCandle(
            instrument_id=config.instrument_id,
            timeframe=config.timeframe,
            open_time=start + index * config.timeframe.duration,
            close_time=start + (index + 1) * config.timeframe.duration,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("10"),
            is_final=True,
            source=BACKTEST_SOURCE,
        )
        for index in range(count)
    )


async def test_backtest_migration_job_lifecycle_and_decimal_json_round_trip(
    backtest_database: tuple[async_sessionmaker[AsyncSession], AsyncEngine, Migration, Migration],
) -> None:
    sessions, engine, migration_0006, migration_0007 = backtest_database
    repository = BacktestRepository(sessions)
    job_request = request()
    async with sessions() as session, session.begin():
        inserted = await CandleRepository(session).add_finalized(candles(job_request))
    assert inserted.inserted == DEFAULT_INDICATOR_SETTINGS.warmup_intervals + 1

    def runner(config: BacktestConfig, series: Sequence[OHLCVCandle]) -> BacktestPerformanceReport:
        return build_performance_report(
            run_backtest(
                config,
                series,
                indicator_settings=DEFAULT_INDICATOR_SETTINGS,
            )
        )

    manager = BacktestJobManager(
        repository,
        max_intervals=1,
        utc_clock=lambda: T0 + timedelta(days=1),
        runner=runner,
    )
    queued, created = await manager.create(job_request)
    repeated, repeated_created = await manager.create(job_request)
    with pytest.raises(BacktestJobConflict):
        await manager.create(replace(job_request, starting_cash=Decimal("2000")))
    assert created is True and repeated_created is False
    assert queued.status is BacktestJobStatus.QUEUED
    assert repeated.id == queued.id
    await manager.shutdown()

    succeeded = await repository.get(job_request.job_id)
    assert succeeded is not None
    assert succeeded.status is BacktestJobStatus.SUCCEEDED
    assert succeeded.report is not None
    (listed,) = await repository.list_recent(10)
    assert listed.id == succeeded.id
    assert listed.report is None
    assert listed.report_available is True
    async with sessions() as session:
        raw_report = await session.scalar(
            select(BacktestJobRecord.report).where(BacktestJobRecord.id == job_request.job_id)
        )
    assert isinstance(raw_report, dict)
    stored = cast(dict[str, dict[str, object]], raw_report)
    assert isinstance(stored["financials"]["total_return"], str)
    assert stored["config"]["starting_cash"] == "1000"

    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: apply_migration(sync, migration_0007.downgrade))
        tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
        assert "backtest_jobs" not in tables
        assert "candle_backfill_jobs" in tables
        await connection.run_sync(lambda sync: apply_migration(sync, migration_0006.downgrade))


@pytest.mark.parametrize("transition", ["failed", "interrupted_queued", "interrupted_running"])
async def test_reports_are_sql_null_for_new_failed_and_interrupted_jobs(
    backtest_database: tuple[async_sessionmaker[AsyncSession], AsyncEngine, Migration, Migration],
    transition: str,
) -> None:
    sessions, _, _, _ = backtest_database
    repository = BacktestRepository(sessions)
    job_request = request()
    queued = await repository.create(job_request, T0)
    assert queued.status is BacktestJobStatus.QUEUED
    async with sessions() as session:
        is_sql_null = await session.scalar(
            select(BacktestJobRecord.report.is_(None)).where(
                BacktestJobRecord.id == job_request.job_id
            )
        )
    assert is_sql_null is True

    if transition != "interrupted_queued":
        running = await repository.mark_running(job_request.job_id, T0 + timedelta(seconds=1))
        assert running.status is BacktestJobStatus.RUNNING
    if transition == "failed":
        await repository.finish(
            job_request.job_id,
            status=BacktestJobStatus.FAILED,
            error_code="no_candles",
            report=None,
            finished_at=T0 + timedelta(seconds=2),
        )
        expected_code = "no_candles"
    else:
        manager = BacktestJobManager(
            repository,
            max_intervals=1,
            utc_clock=lambda: T0 + timedelta(seconds=2),
        )
        await manager.startup()
        expected_code = "interrupted"

    failed = await repository.get(job_request.job_id)
    assert failed is not None
    assert failed.status is BacktestJobStatus.FAILED
    assert failed.error_code == expected_code
    assert failed.report is None
    assert failed.report_available is False
    async with sessions() as session:
        is_sql_null = await session.scalar(
            select(BacktestJobRecord.report.is_(None)).where(
                BacktestJobRecord.id == job_request.job_id
            )
        )
    assert is_sql_null is True
