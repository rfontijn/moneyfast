"""Authenticated API for starting and observing historical candle backfills."""

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictStr, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.api.v1.admin import require_admin
from app.core.config import Settings
from app.domain.market import InstrumentId, TimeFrame
from app.infrastructure.database import Database
from app.infrastructure.persistence import InstrumentRepository
from app.market_data.candles.backfill import (
    BackfillAlreadyRunning,
    BackfillJob,
    BackfillJobConflict,
    BackfillRequest,
    BackfillStoreUnavailable,
    HistoricalBackfillManager,
)

router = APIRouter(
    prefix="/api/v1/admin/candle-backfills",
    tags=["admin", "historical-candles"],
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid administrator bearer token."},
        404: {"description": "Unknown candle backfill job."},
        409: {"description": "Job ID conflict or another backfill is running."},
        503: {"description": "The backfill store is unavailable."},
    },
)


class CandleBackfillCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: UUID
    market: StrictStr = Field(pattern=r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}$")
    timeframe: TimeFrame
    start: AwareDatetime
    end: AwareDatetime
    actor: StrictStr = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.@-]+$")

    @field_validator("job_id", mode="before")
    @classmethod
    def _parse_job_id(cls, value: object) -> object:
        return UUID(value) if isinstance(value, str) else value

    @field_validator("timeframe", mode="before")
    @classmethod
    def _parse_timeframe(cls, value: object) -> object:
        return TimeFrame(value) if isinstance(value, str) else value

    @field_validator("start", "end", mode="before")
    @classmethod
    def _parse_datetime(cls, value: object) -> object:
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    @field_validator("start", "end")
    @classmethod
    def _normalize_datetime(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError("datetime is outside the supported UTC range") from None


class CandleBackfillJobResponse(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    id: UUID
    market: str
    timeframe: TimeFrame
    source: str
    range_start: AwareDatetime
    range_end: AwareDatetime
    status: str
    cursor: AwareDatetime
    fetched_count: int
    inserted_count: int
    duplicate_count: int
    rejected_count: int
    out_of_window_count: int
    error_code: str | None
    requested_by: str
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    expected_intervals: int
    processed_intervals: int

    @classmethod
    def of(cls, job: BackfillJob) -> "CandleBackfillJobResponse":
        return cls(
            id=job.id,
            market=job.market,
            timeframe=job.timeframe,
            source=job.source,
            range_start=job.range_start,
            range_end=job.range_end,
            status=job.status.value,
            cursor=job.cursor,
            fetched_count=job.fetched_count,
            inserted_count=job.inserted_count,
            duplicate_count=job.duplicate_count,
            rejected_count=job.rejected_count,
            out_of_window_count=job.out_of_window_count,
            error_code=job.error_code,
            requested_by=job.requested_by,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            expected_intervals=job.expected_intervals,
            processed_intervals=job.processed_intervals,
        )


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise HTTPException(503, detail={"code": "backfill_store_unavailable"})
    return settings


def _manager(request: Request) -> HistoricalBackfillManager:
    manager = getattr(request.app.state, "candle_backfill_manager", None)
    if not isinstance(manager, HistoricalBackfillManager):
        raise HTTPException(503, detail={"code": "backfill_store_unavailable"})
    return manager


def _store_unavailable() -> HTTPException:
    return HTTPException(503, detail={"code": "backfill_store_unavailable"})


def _invalid(code: str) -> HTTPException:
    return HTTPException(422, detail={"code": code})


@router.post(
    "",
    response_model=CandleBackfillJobResponse,
    status_code=202,
    responses={
        200: {"description": "An identical job ID and request already exist."},
        202: {"description": "A new backfill job was accepted."},
        422: {"description": "The requested market or time range is invalid."},
    },
)
async def create_candle_backfill(
    body: CandleBackfillCreateRequest,
    request: Request,
    response: Response,
) -> CandleBackfillJobResponse:
    settings = _settings(request)
    manager = _manager(request)
    start = body.start
    end = body.end
    timeframe = body.timeframe
    if start >= end:
        raise _invalid("invalid_range")
    if timeframe.interval_start(start) != start or timeframe.interval_start(end) != end:
        raise _invalid("unaligned_range")
    now = manager.utc_now()
    latest_allowed_end = timeframe.interval_start(
        now - timedelta(seconds=settings.historical_backfill_settlement_seconds)
    )
    if end > latest_allowed_end:
        raise _invalid("end_not_finalizable")
    interval_count = (end - start) // timeframe.duration
    if interval_count > settings.historical_backfill_max_intervals:
        raise _invalid("range_too_large")
    if body.market not in settings.bitvavo_markets:
        raise _invalid("market_not_allowed")

    database = getattr(request.app.state, "database", None)
    if not isinstance(database, Database):
        raise _store_unavailable()
    try:
        async with database.session_factory() as session:
            instrument = await InstrumentRepository(session).get_by_provider_id(
                "bitvavo", body.market
            )
    except SQLAlchemyError:
        raise _store_unavailable() from None
    if instrument is None:
        raise _invalid("instrument_mapping_not_found")

    try:
        job, created = await manager.create(
            BackfillRequest(
                job_id=body.job_id,
                market=body.market,
                instrument_id=InstrumentId(instrument.id),
                timeframe=timeframe,
                range_start=start,
                range_end=end,
                requested_by=body.actor,
            )
        )
    except BackfillJobConflict:
        raise HTTPException(409, detail={"code": "job_id_conflict"}) from None
    except BackfillAlreadyRunning:
        raise HTTPException(409, detail={"code": "backfill_in_progress"}) from None
    except BackfillStoreUnavailable:
        raise _store_unavailable() from None
    response.status_code = 202 if created else 200
    return CandleBackfillJobResponse.of(job)


@router.get("", response_model=tuple[CandleBackfillJobResponse, ...])
async def list_candle_backfills(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> tuple[CandleBackfillJobResponse, ...]:
    try:
        jobs = await _manager(request).list_recent(limit)
    except BackfillStoreUnavailable:
        raise _store_unavailable() from None
    return tuple(CandleBackfillJobResponse.of(job) for job in jobs)


@router.get("/{job_id}", response_model=CandleBackfillJobResponse)
async def get_candle_backfill(
    job_id: UUID,
    request: Request,
) -> CandleBackfillJobResponse:
    try:
        job = await _manager(request).get(job_id)
    except BackfillStoreUnavailable:
        raise _store_unavailable() from None
    if job is None:
        raise HTTPException(404, detail={"code": "unknown_job"})
    return CandleBackfillJobResponse.of(job)


@router.post("/{job_id}/cancel", response_model=CandleBackfillJobResponse)
async def cancel_candle_backfill(
    job_id: UUID,
    request: Request,
) -> CandleBackfillJobResponse:
    try:
        job = await _manager(request).cancel(job_id)
    except BackfillStoreUnavailable:
        raise _store_unavailable() from None
    if job is None:
        raise HTTPException(404, detail={"code": "unknown_job"})
    return CandleBackfillJobResponse.of(job)
