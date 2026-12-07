"""Offline tests for the authenticated historical-candle backfill API."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application import create_app
from app.core.config import Settings
from app.domain.market import Instrument, InstrumentId, MarketType, OHLCVCandle, TimeFrame
from app.infrastructure.database import Database
from app.infrastructure.persistence.market_repository import InstrumentRepository
from app.market_data.candles.backfill import (
    BackfillJob,
    BackfillRequest,
    BackfillStatus,
    HistoricalBackfillManager,
    HistoricalCandlePage,
)

TOKEN = "candle-backfill-token-" + "x" * 43
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ROOT = "/api/v1/admin/candle-backfills"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=2)
INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000123"))


class MemoryStore:
    def __init__(self) -> None:
        self.jobs: dict[UUID, BackfillJob] = {}

    async def create(self, request: BackfillRequest, created_at: datetime) -> BackfillJob:
        job = BackfillJob(
            id=request.job_id,
            market=request.market,
            instrument_id=request.instrument_id,
            timeframe=request.timeframe,
            source="bitvavo_history",
            range_start=request.range_start,
            range_end=request.range_end,
            status=BackfillStatus.QUEUED,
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
        self.jobs[job.id] = job
        return job

    async def get(self, job_id: UUID) -> BackfillJob | None:
        return self.jobs.get(job_id)

    async def list_recent(self, limit: int) -> tuple[BackfillJob, ...]:
        return tuple(self.jobs.values())[:limit]

    async def mark_running(self, job_id: UUID, started_at: datetime) -> BackfillJob:
        job = replace(
            self.jobs[job_id],
            status=BackfillStatus.RUNNING,
            started_at=started_at,
        )
        self.jobs[job_id] = job
        return job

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
        job = replace(self.jobs[job_id], cursor=cursor, fetched_count=fetched)
        self.jobs[job_id] = job
        return job

    async def finish(
        self,
        job_id: UUID,
        *,
        status: BackfillStatus,
        error_code: str | None,
        finished_at: datetime,
    ) -> BackfillJob:
        job = replace(
            self.jobs[job_id],
            status=status,
            error_code=error_code,
            finished_at=finished_at,
        )
        self.jobs[job_id] = job
        return job

    async def interrupt_open_jobs(self, finished_at: datetime) -> None:
        return None


@asynccontextmanager
async def fake_session() -> AsyncIterator[AsyncSession]:
    yield cast(AsyncSession, object())


class FakeDatabase(Database):
    def __init__(self) -> None:
        self.session_factory = cast(async_sessionmaker[AsyncSession], fake_session)


class EmptyProvider:
    async def fetch_window(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        window_start: datetime,
        window_end: datetime,
        /,
    ) -> HistoricalCandlePage:
        return HistoricalCandlePage(())


def enabled_settings(base: Settings) -> Settings:
    return base.model_copy(
        update={
            "admin_api_enabled": True,
            "admin_api_token": SecretStr(TOKEN),
            "historical_backfill_enabled": True,
            "historical_backfill_max_intervals": 10,
            "bitvavo_markets": ("BTC-EUR",),
        }
    )


@pytest_asyncio.fixture
async def backfill_client(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, HistoricalBackfillManager]]:
    app: FastAPI = create_app(enabled_settings(settings))
    store = MemoryStore()
    manager = HistoricalBackfillManager(
        store,
        EmptyProvider(),
        settlement_seconds=60,
        request_interval_seconds=0.25,
        rate_limit_cooldown_seconds=900,
        clock=lambda: NOW,
    )
    app.state.candle_backfill_manager = manager
    app.state.database = FakeDatabase()

    async def lookup_instrument(
        self: InstrumentRepository,
        source: str,
        external_id: str,
    ) -> Instrument | None:
        if source == "bitvavo" and external_id == "BTC-EUR":
            return _instrument()
        return None

    monkeypatch.setattr(InstrumentRepository, "get_by_provider_id", lookup_instrument)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as client:
        yield client, manager
    await manager.shutdown()


def _instrument() -> Instrument:
    return Instrument(
        id=INSTRUMENT_ID,
        symbol="BTC-EUR",
        base_asset="BTC",
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
    )


def create_body(*, job_id: UUID | None = None, **changes: object) -> dict[str, object]:
    body: dict[str, object] = {
        "job_id": str(uuid4() if job_id is None else job_id),
        "market": "BTC-EUR",
        "timeframe": "1m",
        "start": T0.isoformat(),
        "end": (T0 + timedelta(minutes=2)).isoformat(),
        "actor": "operator",
    }
    return body | changes


def test_backfill_routes_are_not_registered_when_disabled(settings: Settings) -> None:
    app = create_app(settings)

    assert not any(path.startswith(ROOT) for path in app.openapi()["paths"])


@pytest.mark.asyncio
async def test_backfill_routes_require_admin_auth_and_never_cache(
    backfill_client: tuple[AsyncClient, HistoricalBackfillManager],
) -> None:
    client, _ = backfill_client
    unauthorized = await client.get(ROOT, headers={"Authorization": "Bearer wrong"})
    assert unauthorized.status_code == 401
    assert unauthorized.headers["cache-control"] == "no-store"
    assert unauthorized.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_create_idempotency_list_get_cancel_and_unknown_job(
    backfill_client: tuple[AsyncClient, HistoricalBackfillManager],
) -> None:
    client, manager = backfill_client
    job_id = uuid4()
    body = create_body(job_id=job_id)

    created = await client.post(ROOT, json=body)
    repeated = await client.post(ROOT, json=body)
    conflict = await client.post(
        ROOT,
        json=create_body(job_id=job_id, end=(T0 + timedelta(minutes=3)).isoformat()),
    )

    assert created.status_code == 202
    assert repeated.status_code == 200
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "job_id_conflict"
    assert created.json()["id"] == str(job_id)
    assert created.json()["source"] == "bitvavo_history"
    assert created.json()["expected_intervals"] == 2
    assert all(
        item.headers["cache-control"] == "no-store" for item in (created, repeated, conflict)
    )
    task = manager._task
    assert task is not None
    await task

    listed = await client.get(ROOT)
    fetched = await client.get(f"{ROOT}/{job_id}")
    cancelled = await client.post(f"{ROOT}/{job_id}/cancel")
    missing = await client.get(f"{ROOT}/{uuid4()}")
    assert listed.status_code == fetched.status_code == cancelled.status_code == 200
    assert listed.json()[0]["id"] == str(job_id)
    assert fetched.json()["id"] == str(job_id)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "unknown_job"
    assert all(
        item.headers["cache-control"] == "no-store"
        for item in (listed, fetched, cancelled, missing)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"end": T0.isoformat()}, "invalid_range"),
        ({"start": "2026-01-05T10:00:30Z"}, "unaligned_range"),
        ({"end": "2026-01-05T10:00:30Z"}, "unaligned_range"),
        ({"end": "2026-01-08T00:00:00Z"}, "end_not_finalizable"),
        ({"market": "ETH-EUR"}, "market_not_allowed"),
        (
            {"timeframe": "5m", "end": (T0 + timedelta(minutes=55)).isoformat()},
            "range_too_large",
        ),
    ],
)
async def test_create_rejects_invalid_range_allowlist_and_size(
    backfill_client: tuple[AsyncClient, HistoricalBackfillManager],
    changes: dict[str, object],
    code: str,
) -> None:
    client, _ = backfill_client

    response = await client.post(ROOT, json=create_body() | changes)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == code
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("start", "0001-01-01T00:00:00+01:00"),
        ("end", "9999-12-31T23:00:00-01:00"),
    ],
)
async def test_dates_outside_utc_range_are_rejected_with_422(
    backfill_client: tuple[AsyncClient, HistoricalBackfillManager],
    field: str,
    value: str,
) -> None:
    client, _ = backfill_client

    response = await client.post(ROOT, json=create_body() | {field: value})

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_rejects_unknown_fields_and_unmapped_market(
    backfill_client: tuple[AsyncClient, HistoricalBackfillManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = backfill_client
    extra = await client.post(ROOT, json=create_body(extra=True))

    async def no_mapping(
        self: InstrumentRepository,
        source: str,
        external_id: str,
    ) -> Instrument | None:
        return None

    monkeypatch.setattr(InstrumentRepository, "get_by_provider_id", no_mapping)
    unmapped = await client.post(ROOT, json=create_body())

    assert extra.status_code == 422
    assert unmapped.status_code == 422
    assert unmapped.json()["detail"]["code"] == "instrument_mapping_not_found"
