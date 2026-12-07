"""Transactional persistence for backtest jobs and their historical candle inputs."""

import json
from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.backtesting.jobs import (
    BACKTEST_SOURCE,
    BacktestJob,
    BacktestJobRequest,
    BacktestJobStatus,
    BacktestStoreUnavailable,
    validate_performance_report_json,
)
from app.backtesting.models import BacktestConfig
from app.backtesting.report import BacktestPerformanceReport, BacktestReportError
from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.infrastructure.persistence.backtest_records import BacktestJobRecord
from app.infrastructure.persistence.market_repository import CandleRepository


def _job(record: BacktestJobRecord, *, include_report: bool) -> BacktestJob:
    report_available = record.report is not None
    if (record.status == BacktestJobStatus.SUCCEEDED.value) != report_available:
        raise BacktestReportError("Stored job status and report availability do not match.")
    report: BacktestPerformanceReport | None = None
    if include_report and record.report is not None:
        try:
            report = validate_performance_report_json(json.dumps(record.report, allow_nan=False))
        except TypeError, ValueError:
            raise BacktestReportError("Stored backtest report is invalid.") from None
    elif include_report and record.status == BacktestJobStatus.SUCCEEDED.value:
        raise BacktestReportError("Stored successful backtest has no report.")
    if report is not None and (
        report.config.instrument_id != InstrumentId(record.instrument_id)
        or report.config.timeframe is not TimeFrame(record.timeframe)
        or report.config.source != record.source
        or report.config.start != record.range_start
        or report.config.end != record.range_end
    ):
        raise BacktestReportError("Stored report does not match its backtest job.")
    return BacktestJob(
        id=record.id,
        market=record.market,
        instrument_id=InstrumentId(record.instrument_id),
        timeframe=TimeFrame(record.timeframe),
        source=record.source,
        range_start=record.range_start,
        range_end=record.range_end,
        status=BacktestJobStatus(record.status),
        requested_by=record.requested_by,
        request_payload=record.request_payload,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        error_code=record.error_code,
        report_available=report_available,
        report=report,
    )


class BacktestRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create(self, request: BacktestJobRequest, created_at: datetime) -> BacktestJob:
        config = request.config
        try:
            async with self._session_factory() as session, session.begin():
                record = BacktestJobRecord(
                    id=request.job_id,
                    market=request.market,
                    instrument_id=config.instrument_id,
                    timeframe=config.timeframe.value,
                    source=config.source,
                    range_start=config.start,
                    range_end=config.end,
                    requested_by=request.requested_by,
                    request_payload=request.request_payload,
                    status=BacktestJobStatus.QUEUED.value,
                    error_code=None,
                    report=None,
                    created_at=created_at,
                    started_at=None,
                    finished_at=None,
                )
                session.add(record)
                await session.flush()
                return _job(record, include_report=False)
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def get(self, job_id: UUID) -> BacktestJob | None:
        try:
            async with self._session_factory() as session:
                record = await session.get(BacktestJobRecord, job_id)
                return None if record is None else _job(record, include_report=True)
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def list_recent(self, limit: int) -> tuple[BacktestJob, ...]:
        try:
            async with self._session_factory() as session:
                records = await session.execute(
                    select(
                        BacktestJobRecord.id.label("id"),
                        BacktestJobRecord.market.label("market"),
                        BacktestJobRecord.instrument_id.label("instrument_id"),
                        BacktestJobRecord.timeframe.label("timeframe"),
                        BacktestJobRecord.source.label("source"),
                        BacktestJobRecord.range_start.label("range_start"),
                        BacktestJobRecord.range_end.label("range_end"),
                        BacktestJobRecord.status.label("status"),
                        BacktestJobRecord.requested_by.label("requested_by"),
                        BacktestJobRecord.created_at.label("created_at"),
                        BacktestJobRecord.started_at.label("started_at"),
                        BacktestJobRecord.finished_at.label("finished_at"),
                        BacktestJobRecord.error_code.label("error_code"),
                        BacktestJobRecord.report.is_not(None).label("report_available"),
                    )
                    .order_by(BacktestJobRecord.created_at.desc(), BacktestJobRecord.id)
                    .limit(limit)
                )
                return tuple(
                    BacktestJob(
                        id=row.id,
                        market=row.market,
                        instrument_id=InstrumentId(row.instrument_id),
                        timeframe=TimeFrame(row.timeframe),
                        source=row.source,
                        range_start=row.range_start,
                        range_end=row.range_end,
                        status=BacktestJobStatus(row.status),
                        requested_by=row.requested_by,
                        request_payload={},
                        created_at=row.created_at,
                        started_at=row.started_at,
                        finished_at=row.finished_at,
                        error_code=row.error_code,
                        report_available=row.report_available,
                        report=None,
                    )
                    for row in records
                )
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BacktestJob:
        try:
            async with self._session_factory() as session, session.begin():
                record = await session.get(BacktestJobRecord, job_id, with_for_update=True)
                if record is None or record.status != BacktestJobStatus.QUEUED.value:
                    raise BacktestStoreUnavailable
                record.status = BacktestJobStatus.RUNNING.value
                record.started_at = started_at
                await session.flush()
                return _job(record, include_report=False)
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BacktestJobStatus,
        error_code: str | None,
        report: BacktestPerformanceReport | None,
        finished_at: datetime,
    ) -> BacktestJob:
        if status not in {BacktestJobStatus.SUCCEEDED, BacktestJobStatus.FAILED}:
            raise ValueError("A backtest job must finish in a terminal state.")
        if (status is BacktestJobStatus.SUCCEEDED) != (report is not None):
            raise ValueError("Only a successful backtest job may contain a report.")
        if (status is BacktestJobStatus.FAILED) != (error_code is not None):
            raise ValueError("A failed backtest job requires one fixed error code.")

        try:
            async with self._session_factory() as session, session.begin():
                record = await session.get(BacktestJobRecord, job_id, with_for_update=True)
                if record is None or record.status not in {
                    BacktestJobStatus.QUEUED.value,
                    BacktestJobStatus.RUNNING.value,
                }:
                    raise BacktestStoreUnavailable
                record.status = status.value
                record.error_code = error_code
                record.report = None if report is None else report.model_dump(mode="json")
                record.finished_at = finished_at
                await session.flush()
                return _job(record, include_report=report is not None)
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        try:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    update(BacktestJobRecord)
                    .where(
                        BacktestJobRecord.status.in_(
                            [
                                BacktestJobStatus.QUEUED.value,
                                BacktestJobStatus.RUNNING.value,
                            ]
                        )
                    )
                    .values(
                        status=BacktestJobStatus.FAILED.value,
                        error_code="interrupted",
                        report=None,
                        finished_at=finished_at,
                    )
                )
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None

    async def list_candles(
        self,
        config: BacktestConfig,
        start: datetime,
        end: datetime,
    ) -> Sequence[OHLCVCandle]:
        try:
            async with self._session_factory() as session:
                return await CandleRepository(session).list_range(
                    config.instrument_id,
                    config.timeframe,
                    BACKTEST_SOURCE,
                    start,
                    end,
                )
        except SQLAlchemyError:
            raise BacktestStoreUnavailable from None
