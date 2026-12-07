"""Authenticated administration API for offline backtest jobs."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
    field_validator,
)
from sqlalchemy.exc import SQLAlchemyError

from app.api.v1.admin import require_admin
from app.backtesting.jobs import (
    BACKTEST_TIMEFRAME,
    BacktestAlreadyRunning,
    BacktestJob,
    BacktestJobConflict,
    BacktestJobManager,
    BacktestJobRequest,
    BacktestJobStatus,
    BacktestRequestInvalid,
    BacktestStoreUnavailable,
    normalized_request_payload,
    validate_backtest_decimal,
)
from app.backtesting.models import AssumptionOrigin, ExecutionAssumptions
from app.backtesting.report import BacktestPerformanceReport, BacktestReportError
from app.core.config import Settings
from app.domain.market import InstrumentId, TimeFrame
from app.domain.market.values import PositiveDecimal
from app.infrastructure.database import Database
from app.infrastructure.persistence import InstrumentRepository

router = APIRouter(
    prefix="/api/v1/admin/backtests",
    tags=["admin", "backtesting"],
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid administrator bearer token."},
        404: {"description": "Unknown backtest job."},
        409: {"description": "Job ID conflict or another backtest is running."},
        503: {"description": "The backtest store or report is unavailable."},
    },
)


def _financial_from_wire(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return validate_backtest_decimal(value)
    if (
        not isinstance(value, str)
        or len(value) > 160
        or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value)
    ):
        raise ValueError("financial values must be bounded decimal strings")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise ValueError("financial values must be decimal strings") from None
    return validate_backtest_decimal(parsed)


class BacktestCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: UUID
    market: StrictStr = Field(pattern=r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}$")
    timeframe: TimeFrame
    start: AwareDatetime
    end: AwareDatetime
    starting_cash: PositiveDecimal
    desired_quantity: PositiveDecimal
    assumptions: ExecutionAssumptions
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

    @field_validator("starting_cash", "desired_quantity", mode="before")
    @classmethod
    def _parse_financial_values(cls, value: object) -> Decimal:
        return _financial_from_wire(value)

    @field_validator("assumptions", mode="before")
    @classmethod
    def _parse_assumptions(cls, value: object) -> object:
        if isinstance(value, ExecutionAssumptions):
            value = value.model_dump(mode="python")
        if not isinstance(value, dict):
            return value
        decimal_fields = (
            "price_step",
            "quantity_step",
            "minimum_base_quantity",
            "minimum_quote_notional",
            "taker_fee_rate",
            "spread_fraction",
            "slippage_fraction",
        )
        converted = dict(value)
        for name in decimal_fields:
            converted[name] = _financial_from_wire(value.get(name))
        origin = converted.get("origin")
        if isinstance(origin, str):
            converted["origin"] = AssumptionOrigin(origin)
        return ExecutionAssumptions.model_validate(converted)


class BacktestJobResponse(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    id: UUID
    market: str
    timeframe: TimeFrame
    source: str
    range_start: AwareDatetime
    range_end: AwareDatetime
    status: BacktestJobStatus
    requested_by: str
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    error_code: str | None
    report_available: bool

    @classmethod
    def of(cls, job: BacktestJob) -> "BacktestJobResponse":
        return cls(
            id=job.id,
            market=job.market,
            timeframe=job.timeframe,
            source=job.source,
            range_start=job.range_start,
            range_end=job.range_end,
            status=job.status,
            requested_by=job.requested_by,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            error_code=job.error_code,
            report_available=job.report_available,
        )


class BacktestJobDetailResponse(BacktestJobResponse):
    report: BacktestPerformanceReport | None = None

    @classmethod
    def of(cls, job: BacktestJob) -> "BacktestJobDetailResponse":
        return cls(
            **BacktestJobResponse.of(job).model_dump(),
            report=job.report,
        )


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise HTTPException(503, detail={"code": "store_unavailable"})
    return settings


def _manager(request: Request) -> BacktestJobManager:
    manager = getattr(request.app.state, "backtest_job_manager", None)
    if not isinstance(manager, BacktestJobManager):
        raise HTTPException(503, detail={"code": "store_unavailable"})
    return manager


def _store_unavailable() -> HTTPException:
    return HTTPException(503, detail={"code": "store_unavailable"})


def _report_unavailable() -> HTTPException:
    return HTTPException(503, detail={"code": "report_failed"})


def _invalid(code: str) -> HTTPException:
    return HTTPException(422, detail={"code": code})


@router.post(
    "",
    response_model=BacktestJobResponse,
    status_code=202,
    responses={
        200: {"description": "An identical job ID and request already exist."},
        202: {"description": "A new backtest job was accepted."},
        422: {"description": "The requested backtest input is invalid."},
    },
)
async def create_backtest(
    body: BacktestCreateRequest,
    request: Request,
    response: Response,
) -> BacktestJobResponse:
    settings = _settings(request)
    manager = _manager(request)
    try:
        existing = await manager.get(body.job_id)
    except BacktestStoreUnavailable:
        raise _store_unavailable() from None
    except BacktestReportError:
        raise _report_unavailable() from None
    if existing is not None:
        payload = normalized_request_payload(
            job_id=body.job_id,
            market=body.market,
            timeframe=body.timeframe,
            start=body.start,
            end=body.end,
            starting_cash=body.starting_cash,
            desired_quantity=body.desired_quantity,
            assumptions=body.assumptions,
            actor=body.actor,
        )
        if existing.request_payload != payload:
            raise HTTPException(409, detail={"code": "job_id_conflict"})
        response.status_code = 200
        return BacktestJobResponse.of(existing)

    if body.timeframe is not BACKTEST_TIMEFRAME:
        raise _invalid("unsupported_timeframe")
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
            BacktestJobRequest(
                job_id=body.job_id,
                market=body.market,
                instrument_id=InstrumentId(instrument.id),
                quote_asset=instrument.quote_asset,
                start=body.start,
                end=body.end,
                starting_cash=body.starting_cash,
                desired_quantity=body.desired_quantity,
                assumptions=body.assumptions,
                requested_by=body.actor,
            )
        )
    except BacktestJobConflict:
        raise HTTPException(409, detail={"code": "job_id_conflict"}) from None
    except BacktestAlreadyRunning:
        raise HTTPException(409, detail={"code": "backtest_in_progress"}) from None
    except BacktestRequestInvalid as error:
        raise _invalid(error.code) from None
    except BacktestStoreUnavailable:
        raise _store_unavailable() from None
    except BacktestReportError:
        raise _report_unavailable() from None
    except ValidationError:
        raise _invalid("invalid_backtest_input") from None
    response.status_code = 202 if created else 200
    return BacktestJobResponse.of(job)


@router.get("", response_model=tuple[BacktestJobResponse, ...])
async def list_backtests(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> tuple[BacktestJobResponse, ...]:
    try:
        jobs = await _manager(request).list_recent(limit)
    except BacktestStoreUnavailable:
        raise _store_unavailable() from None
    return tuple(BacktestJobResponse.of(job) for job in jobs)


@router.get("/{job_id}", response_model=BacktestJobDetailResponse)
async def get_backtest(
    job_id: UUID,
    request: Request,
) -> BacktestJobDetailResponse:
    try:
        job = await _manager(request).get(job_id)
    except BacktestStoreUnavailable:
        raise _store_unavailable() from None
    except BacktestReportError:
        raise _report_unavailable() from None
    if job is None:
        raise HTTPException(404, detail={"code": "unknown_job"})
    return BacktestJobDetailResponse.of(job)
