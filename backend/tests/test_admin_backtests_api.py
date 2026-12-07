"""Offline tests for the authenticated backtest-jobs API."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application import create_app
from app.backtesting.engine import run_backtest
from app.backtesting.jobs import (
    BACKTEST_SOURCE,
    BacktestJob,
    BacktestJobManager,
    BacktestJobRequest,
    BacktestJobStatus,
)
from app.backtesting.models import BacktestConfig, ExecutionAssumptions
from app.backtesting.report import BacktestPerformanceReport, build_performance_report
from app.core.config import Settings
from app.domain.market import (
    Instrument,
    InstrumentId,
    MarketType,
    OHLCVCandle,
    TimeFrame,
)
from app.indicators import DEFAULT_INDICATOR_SETTINGS
from app.infrastructure.database import Database
from app.infrastructure.persistence.market_repository import InstrumentRepository

TOKEN = "backtest-admin-token-" + "x" * 43
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ROOT = "/api/v1/admin/backtests"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=2, seconds=30)
INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000124"))


class MemoryStore:
    def __init__(self) -> None:
        self.jobs: dict[UUID, BacktestJob] = {}
        self.fail_get = False

    async def create(self, request: BacktestJobRequest, created_at: datetime) -> BacktestJob:
        config = request.config
        job = BacktestJob(
            id=request.job_id,
            market=request.market,
            instrument_id=config.instrument_id,
            timeframe=config.timeframe,
            source=config.source,
            range_start=config.start,
            range_end=config.end,
            status=BacktestJobStatus.QUEUED,
            requested_by=request.requested_by,
            request_payload=request.request_payload,
            created_at=created_at,
            started_at=None,
            finished_at=None,
            error_code=None,
            report_available=False,
        )
        self.jobs[job.id] = job
        return job

    async def get(self, job_id: UUID) -> BacktestJob | None:
        if self.fail_get:
            from app.backtesting.jobs import BacktestStoreUnavailable

            raise BacktestStoreUnavailable
        return self.jobs.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BacktestJob, ...]:
        jobs = sorted(self.jobs.values(), key=lambda job: job.created_at, reverse=True)
        return tuple(jobs[:limit])

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BacktestJob:
        job = replace(
            self.jobs[job_id],
            status=BacktestJobStatus.RUNNING,
            started_at=started_at,
        )
        self.jobs[job_id] = job
        return job

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BacktestJobStatus,
        error_code: str | None,
        report: BacktestPerformanceReport | None,
        finished_at: datetime,
    ) -> BacktestJob:
        job = replace(
            self.jobs[job_id],
            status=status,
            error_code=error_code,
            report=report,
            report_available=report is not None,
            finished_at=finished_at,
        )
        self.jobs[job_id] = job
        return job

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        return None

    async def list_candles(
        self,
        _config: BacktestConfig,
        _start: datetime,
        _end: datetime,
    ) -> Sequence[OHLCVCandle]:
        return ()


@asynccontextmanager
async def fake_session() -> AsyncIterator[AsyncSession]:
    yield cast(AsyncSession, object())


class FakeDatabase(Database):
    def __init__(self) -> None:
        self.session_factory = cast(async_sessionmaker[AsyncSession], fake_session)


def enabled_settings(base: Settings, *, backtesting: bool = True) -> Settings:
    return base.model_copy(
        update={
            "admin_api_enabled": True,
            "admin_api_token": SecretStr(TOKEN),
            "backtesting_enabled": backtesting,
            "bitvavo_markets": ("BTC-EUR",),
        }
    )


def instrument() -> Instrument:
    return Instrument(
        id=INSTRUMENT_ID,
        symbol="BTC-EUR",
        base_asset="BTC",
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
    )


def assumptions_json() -> dict[str, str]:
    return {
        "price_step": "0.01",
        "quantity_step": "0.001",
        "minimum_base_quantity": "0.001",
        "minimum_quote_notional": "5",
        "taker_fee_rate": "0.001",
        "spread_fraction": "0.001",
        "slippage_fraction": "0.001",
    }


def execution_assumptions() -> ExecutionAssumptions:
    return ExecutionAssumptions(
        price_step=Decimal("0.01"),
        quantity_step=Decimal("0.001"),
        minimum_base_quantity=Decimal("0.001"),
        minimum_quote_notional=Decimal("5"),
        taker_fee_rate=Decimal("0.001"),
        spread_fraction=Decimal("0.001"),
        slippage_fraction=Decimal("0.001"),
    )


def successful_job() -> BacktestJob:
    start = T0 + DEFAULT_INDICATOR_SETTINGS.warmup_intervals * timedelta(minutes=1)
    job_request = BacktestJobRequest(
        job_id=uuid4(),
        market="BTC-EUR",
        instrument_id=INSTRUMENT_ID,
        quote_asset="EUR",
        start=start,
        end=start + timedelta(minutes=1),
        starting_cash=Decimal("1000"),
        desired_quantity=Decimal("1"),
        assumptions=execution_assumptions(),
        requested_by="operator",
    )
    config = job_request.config
    candles = tuple(
        OHLCVCandle(
            instrument_id=config.instrument_id,
            timeframe=config.timeframe,
            open_time=T0 + index * timedelta(minutes=1),
            close_time=T0 + (index + 1) * timedelta(minutes=1),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("10"),
            is_final=True,
            source=BACKTEST_SOURCE,
        )
        for index in range(DEFAULT_INDICATOR_SETTINGS.warmup_intervals + 1)
    )
    report = build_performance_report(
        run_backtest(config, candles, indicator_settings=DEFAULT_INDICATOR_SETTINGS)
    )
    return BacktestJob(
        id=job_request.job_id,
        market=job_request.market,
        instrument_id=config.instrument_id,
        timeframe=config.timeframe,
        source=config.source,
        range_start=config.start,
        range_end=config.end,
        status=BacktestJobStatus.SUCCEEDED,
        requested_by=job_request.requested_by,
        request_payload=job_request.request_payload,
        created_at=NOW - timedelta(minutes=2),
        started_at=NOW - timedelta(minutes=1),
        finished_at=NOW,
        error_code=None,
        report_available=True,
        report=report,
    )


def create_body(*, job_id: UUID | None = None, **changes: object) -> dict[str, object]:
    body: dict[str, object] = {
        "job_id": str(uuid4() if job_id is None else job_id),
        "market": "BTC-EUR",
        "timeframe": "1m",
        "start": T0.isoformat(),
        "end": (T0 + timedelta(minutes=2)).isoformat(),
        "starting_cash": "1000",
        "desired_quantity": "1",
        "assumptions": assumptions_json(),
        "actor": "operator",
    }
    return body | changes


@pytest_asyncio.fixture
async def backtest_client(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI]]:
    app = create_app(enabled_settings(settings))
    store = MemoryStore()
    manager = BacktestJobManager(
        store,
        max_intervals=200_000,
        utc_clock=lambda: NOW,
    )
    app.state.backtest_job_manager = manager
    app.state.database = FakeDatabase()

    async def lookup_instrument(
        _self: InstrumentRepository,
        source: str,
        external_id: str,
    ) -> Instrument | None:
        if source == "bitvavo" and external_id == "BTC-EUR":
            return instrument()
        return None

    monkeypatch.setattr(InstrumentRepository, "get_by_provider_id", lookup_instrument)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        yield client, manager, store, app
    await manager.shutdown()


def test_backtest_router_is_registered_only_when_both_flags_are_enabled(
    settings: Settings,
) -> None:
    admin_only = create_app(enabled_settings(settings, backtesting=False))
    backtesting_without_admin = create_app(
        settings.model_copy(update={"backtesting_enabled": True})
    )

    assert not any(path.startswith(ROOT) for path in admin_only.openapi()["paths"])
    assert not any(path.startswith(ROOT) for path in backtesting_without_admin.openapi()["paths"])


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["", "Bearer wrong"])
async def test_authentication_and_no_store_header(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
    authorization: str,
) -> None:
    client, _, _, _ = backtest_client
    response = await client.get(ROOT, headers={"Authorization": authorization})

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert TOKEN not in response.text


@pytest.mark.asyncio
async def test_strict_request_validation_is_fixed_and_never_caches(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
) -> None:
    client, _, _, _ = backtest_client
    responses = [
        await client.post(ROOT, json=create_body(extra="not-allowed")),
        await client.post(ROOT, json=create_body(starting_cash=1000.0)),
        await client.post(
            ROOT,
            json=create_body(assumptions=assumptions_json() | {"price_step": 0.01}),
        ),
        await client.post(ROOT, json=create_body(start="2026-01-05T10:00:00")),
        await client.post(
            ROOT, json=create_body(assumptions=assumptions_json() | {"extra": "not-allowed"})
        ),
    ]

    assert [response.status_code for response in responses] == [422, 422, 422, 422, 422]
    assert all(response.json() == {"detail": {"code": "invalid_request"}} for response in responses)
    assert all(response.headers["cache-control"] == "no-store" for response in responses)
    assert "1000" not in responses[1].text
    assert "0.01" not in responses[2].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("start", "0001-01-01T00:00:00+01:00"),
        ("end", "9999-12-31T23:00:00-01:00"),
    ],
)
async def test_dates_outside_utc_range_are_rejected_before_job_lookup(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
    field: str,
    value: str,
) -> None:
    client, _, store, _ = backtest_client
    store.fail_get = True

    response = await client.post(ROOT, json=create_body() | {field: value})

    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "invalid_request"}}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_start_must_leave_room_for_warmup_before_minimum_datetime(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
) -> None:
    client, manager, store, _ = backtest_client
    earliest = datetime.min.replace(tzinfo=UTC) + (
        DEFAULT_INDICATOR_SETTINGS.warmup_intervals * timedelta(minutes=1)
    )
    too_early_id = uuid4()
    earliest_id = uuid4()

    too_early = await client.post(
        ROOT,
        json=create_body(
            job_id=too_early_id,
            start=(earliest - timedelta(minutes=1)).isoformat(),
            end=(earliest + timedelta(minutes=1)).isoformat(),
        ),
    )
    accepted = await client.post(
        ROOT,
        json=create_body(
            job_id=earliest_id,
            start=earliest.isoformat(),
            end=(earliest + timedelta(minutes=2)).isoformat(),
        ),
    )
    await manager.shutdown()

    assert too_early.status_code == 422
    assert too_early.json() == {"detail": {"code": "warmup_out_of_range"}}
    assert too_early.headers["cache-control"] == "no-store"
    assert too_early_id not in store.jobs
    assert accepted.status_code == 202
    assert store.jobs[earliest_id].range_start == earliest
    assert store.jobs[earliest_id].error_code == "no_candles"


@pytest.mark.asyncio
async def test_create_idempotency_list_and_unknown_job(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
) -> None:
    client, manager, _, _ = backtest_client
    job_id = uuid4()
    body = create_body(
        job_id=job_id,
        assumptions=assumptions_json() | {"origin": "static_simulation"},
    )

    created = await client.post(ROOT, json=body)
    repeated = await client.post(
        ROOT,
        json=body
        | {
            "start": "2026-01-05T11:00:00+01:00",
            "end": "2026-01-05T11:02:00+01:00",
            "starting_cash": "1000.00",
            "assumptions": assumptions_json() | {"price_step": "0.010"},
        },
    )
    conflict = await client.post(
        ROOT,
        json=create_body(job_id=job_id, end=(T0 + timedelta(minutes=3)).isoformat()),
    )
    assert [created.status_code, repeated.status_code, conflict.status_code] == [202, 200, 409]
    assert conflict.json()["detail"]["code"] == "job_id_conflict"
    assert created.json()["id"] == str(job_id)
    assert created.json()["source"] == "bitvavo_history"
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (created, repeated, conflict)
    )
    await manager.shutdown()

    listed = await client.get(ROOT)
    missing = await client.get(f"{ROOT}/{uuid4()}")
    invalid_limit = await client.get(f"{ROOT}?limit=0")

    assert listed.status_code == 200
    assert "report" not in listed.json()[0]
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "unknown_job"
    assert invalid_limit.status_code == 422
    assert invalid_limit.json() == {"detail": {"code": "invalid_request"}}
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (listed, missing, invalid_limit)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("starting_cash", "1e1000000000"),
        ("starting_cash", "1e-1000000000"),
        ("taker_fee_rate", "0e1000000000"),
        ("desired_quantity", "9" * 65),
        ("price_step", "1e-65"),
        ("starting_cash", "1" * 161),
        ("starting_cash", "NaN"),
        ("desired_quantity", "0"),
        ("price_step", "0"),
        ("taker_fee_rate", "1"),
    ],
)
async def test_invalid_financial_strings_are_rejected_before_creating_a_job(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
    field: str,
    value: str,
) -> None:
    client, _, store, _ = backtest_client
    if field in {"starting_cash", "desired_quantity"}:
        body = create_body() | {field: value}
    else:
        body = create_body(assumptions=assumptions_json() | {field: value})

    response = await client.post(ROOT, json=body)

    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "invalid_request"}}
    assert response.headers["cache-control"] == "no-store"
    assert store.jobs == {}


@pytest.mark.asyncio
async def test_detail_returns_validated_report_but_list_omits_its_payload(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
) -> None:
    client, _, store, _ = backtest_client
    job = successful_job()
    store.jobs[job.id] = job

    detail = await client.get(f"{ROOT}/{job.id}")
    listed = await client.get(ROOT)

    assert detail.status_code == 200
    assert detail.json()["report"]["strategy_id"] == "ema_trend_rsi"
    assert isinstance(detail.json()["report"]["financials"]["total_return"], str)
    assert "report" not in listed.json()[0]
    assert detail.headers["cache-control"] == "no-store"
    assert listed.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_market_allowlist_instrument_mapping_active_conflict_and_store_failure(
    backtest_client: tuple[AsyncClient, BacktestJobManager, MemoryStore, FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, manager, store, _ = backtest_client
    denied_market = await client.post(ROOT, json=create_body(market="ETH-EUR"))
    assert denied_market.status_code == 422
    assert denied_market.json()["detail"]["code"] == "market_not_allowed"

    async def missing_instrument(
        _self: InstrumentRepository, _source: str, _external_id: str
    ) -> Instrument | None:
        return None

    monkeypatch.setattr(InstrumentRepository, "get_by_provider_id", missing_instrument)
    missing_mapping = await client.post(ROOT, json=create_body())
    assert missing_mapping.status_code == 422
    assert missing_mapping.json()["detail"]["code"] == "instrument_mapping_not_found"

    async def known_instrument(
        _self: InstrumentRepository, _source: str, _external_id: str
    ) -> Instrument:
        return instrument()

    monkeypatch.setattr(InstrumentRepository, "get_by_provider_id", known_instrument)
    manager._active_job_id = uuid4()
    active = await client.post(ROOT, json=create_body())
    manager._active_job_id = None
    assert active.status_code == 409
    assert active.json()["detail"]["code"] == "backtest_in_progress"

    store.fail_get = True
    unavailable = await client.post(ROOT, json=create_body())
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"]["code"] == "store_unavailable"
    assert unavailable.headers["cache-control"] == "no-store"


def test_response_report_serialization_uses_decimal_strings() -> None:
    config = BacktestConfig(
        instrument_id=INSTRUMENT_ID,
        source=BACKTEST_SOURCE,
        timeframe=TimeFrame.M1,
        quote_asset="EUR",
        start=T0 + timedelta(minutes=250),
        end=T0 + timedelta(minutes=251),
        starting_cash=Decimal("1000"),
        desired_quantity=Decimal("1"),
        assumptions=execution_assumptions(),
    )
    candles = tuple(
        OHLCVCandle(
            instrument_id=INSTRUMENT_ID,
            timeframe=TimeFrame.M1,
            open_time=T0 + index * timedelta(minutes=1),
            close_time=T0 + (index + 1) * timedelta(minutes=1),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("10"),
            is_final=True,
            source=BACKTEST_SOURCE,
        )
        for index in range(251)
    )
    report = build_performance_report(
        run_backtest(config, candles, indicator_settings=DEFAULT_INDICATOR_SETTINGS)
    )

    assert isinstance(report.model_dump(mode="json")["financials"]["total_return"], str)
