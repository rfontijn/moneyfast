"""Transactional job and candle persistence for historical backfills."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.infrastructure.persistence.backfill_records import CandleBackfillJobRecord
from app.infrastructure.persistence.market_repository import CandleRepository
from app.market_data.candles.backfill import (
    BackfillJob,
    BackfillRequest,
    BackfillStatus,
    BackfillStoreUnavailable,
    HISTORICAL_SOURCE,
)


def _job(record: CandleBackfillJobRecord) -> BackfillJob:
    return BackfillJob(
        id=record.id,
        market=record.market,
        instrument_id=InstrumentId(record.instrument_id),
        timeframe=TimeFrame(record.timeframe),
        source=record.source,
        range_start=record.range_start,
        range_end=record.range_end,
        status=BackfillStatus(record.status),
        cursor=record.cursor,
        fetched_count=record.fetched_count,
        inserted_count=record.inserted_count,
        duplicate_count=record.duplicate_count,
        rejected_count=record.rejected_count,
        out_of_window_count=record.out_of_window_count,
        error_code=record.error_code,
        requested_by=record.requested_by,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
    )


class BackfillRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create(self, request: BackfillRequest, created_at: datetime) -> BackfillJob:
        try:
            async with self._session_factory() as session, session.begin():
                record = CandleBackfillJobRecord(
                    id=request.job_id,
                    market=request.market,
                    instrument_id=request.instrument_id,
                    timeframe=request.timeframe.value,
                    source=HISTORICAL_SOURCE,
                    range_start=request.range_start,
                    range_end=request.range_end,
                    status=BackfillStatus.QUEUED.value,
                    cursor=request.range_start,
                    fetched_count=0,
                    inserted_count=0,
                    duplicate_count=0,
                    rejected_count=0,
                    out_of_window_count=0,
                    error_code=None,
                    requested_by=request.requested_by,
                    created_at=created_at,
                    started_at=None,
                    finished_at=None,
                )
                session.add(record)
                await session.flush()
                return _job(record)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def get(self, job_id: UUID) -> BackfillJob | None:
        try:
            async with self._session_factory() as session:
                record = await session.get(CandleBackfillJobRecord, job_id)
                return None if record is None else _job(record)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def list_recent(self, limit: int) -> tuple[BackfillJob, ...]:
        try:
            async with self._session_factory() as session:
                records = await session.scalars(
                    select(CandleBackfillJobRecord)
                    .order_by(CandleBackfillJobRecord.created_at.desc(), CandleBackfillJobRecord.id)
                    .limit(limit)
                )
                return tuple(_job(record) for record in records)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BackfillJob:
        try:
            async with self._session_factory() as session, session.begin():
                record = await session.get(CandleBackfillJobRecord, job_id, with_for_update=True)
                if record is None:
                    raise BackfillStoreUnavailable
                record.status = BackfillStatus.RUNNING.value
                record.started_at = started_at
                await session.flush()
                return _job(record)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def save_window(
        self,
        job_id: UUID,
        candles: Sequence[OHLCVCandle],
        *,
        cursor: datetime,
        fetched: int,
        rejected: int,
        out_of_window: int,
    ) -> BackfillJob:
        try:
            async with self._session_factory() as session, session.begin():
                record = await session.get(CandleBackfillJobRecord, job_id, with_for_update=True)
                if record is None or cursor <= record.cursor:
                    raise BackfillStoreUnavailable
                result = await CandleRepository(session).add_finalized(candles)
                record.cursor = cursor
                record.fetched_count += fetched
                record.inserted_count += result.inserted
                record.duplicate_count += result.duplicates
                record.rejected_count += rejected
                record.out_of_window_count += out_of_window
                await session.flush()
                return _job(record)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BackfillStatus,
        error_code: str | None,
        finished_at: datetime,
    ) -> BackfillJob:
        try:
            async with self._session_factory() as session, session.begin():
                record = await session.get(CandleBackfillJobRecord, job_id, with_for_update=True)
                if record is None:
                    raise BackfillStoreUnavailable
                if record.status in {
                    BackfillStatus.SUCCEEDED.value,
                    BackfillStatus.FAILED.value,
                    BackfillStatus.CANCELLED.value,
                }:
                    return _job(record)
                record.status = status.value
                record.error_code = error_code
                record.finished_at = finished_at
                await session.flush()
                return _job(record)
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        try:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    update(CandleBackfillJobRecord)
                    .where(
                        CandleBackfillJobRecord.status.in_(
                            [BackfillStatus.QUEUED.value, BackfillStatus.RUNNING.value]
                        )
                    )
                    .values(
                        status=BackfillStatus.FAILED.value,
                        error_code="interrupted",
                        finished_at=finished_at,
                    )
                )
        except SQLAlchemyError:
            raise BackfillStoreUnavailable from None
