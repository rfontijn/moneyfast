from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.models import CandleGap, IndicatorSnapshot
from app.indicators.service import CalculationMetadata
from app.indicators.settings import DEFAULT_INDICATOR_SETTINGS
from app.scanner.assessment import MarketDataSnapshot
from app.scanner.models import (
    MarketScanResult,
    ScanOutcome,
    ScanReason,
    ScanRun,
    ScanRunOutcome,
    ScanTarget,
)
from app.scanner.runtime import ScannerRuntime, get_scanner
from app.scanner.service import ScannerService

pytestmark = pytest.mark.asyncio

OPEN = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=1)
NOW = CLOSE + timedelta(seconds=12)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))


@pytest.fixture
def enabled_scanner(app: FastAPI) -> Iterator[ScannerRuntime]:
    service = MagicMock(spec=ScannerService)
    service.targets = ()
    service.settlement_delay = timedelta(seconds=12)
    service.now.return_value = NOW
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(), candles=None
    )
    scanner = ScannerRuntime(True, service)
    app.dependency_overrides[get_scanner] = lambda: scanner
    try:
        yield scanner
    finally:
        app.dependency_overrides.pop(get_scanner, None)


async def test_disabled_status_and_results_are_explicit(client: AsyncClient) -> None:
    response = await client.get("/api/v1/scanner/status")
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert response.json()["state"] == "disabled"

    results = await client.get("/api/v1/scanner/results")
    assert results.status_code == 503
    assert results.json()["detail"]["code"] == "scanner_disabled"
    schema = (await client.get("/openapi.json")).json()
    assert "/api/v1/scanner/status" in schema["paths"]
    assert "/api/v1/scanner/results" in schema["paths"]
    models = schema["components"]["schemas"]
    assert "trade_last_event_at" in models["FeedObservation"]["properties"]
    assert "pending_input_events" in models["CandleAggregationStatus"]["properties"]
    assert "unhandled_dropped_input_events" in models["CandleAggregationStatus"]["properties"]
    assert "latest_correction_open_time" in models["TimeFrameStatus"]["properties"]
    assert "latest_unverifiable_late_open_time" in models["TimeFrameStatus"]["properties"]
    assert "candle_integrity_unknown" in models["ScanReason"]["enum"]


async def test_enabled_scanner_without_run_returns_503(
    client: AsyncClient, enabled_scanner: ScannerRuntime
) -> None:
    response = await client.get("/api/v1/scanner/results")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_scan_available"


async def test_unexpected_runtime_failure_does_not_serve_an_old_run(
    client: AsyncClient, enabled_scanner: ScannerRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        enabled_scanner._service, "scan", AsyncMock(side_effect=RuntimeError("test failure"))
    )
    await enabled_scanner._run_once()

    response = await client.get("/api/v1/scanner/results")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "last_scan_failed"


async def test_partial_run_is_inspectable_and_decimals_are_strings(
    client: AsyncClient, enabled_scanner: ScannerRuntime
) -> None:
    candle = OHLCVCandle(
        instrument_id=BTC,
        source="bitvavo",
        timeframe=TimeFrame.M1,
        open_time=OPEN,
        close_time=CLOSE,
        open=Decimal("100.0000"),
        high=Decimal("101.0000"),
        low=Decimal("99.0000"),
        close=Decimal("100.0100"),
        volume=Decimal("2.0000"),
        is_final=True,
    )
    indicator = IndicatorSnapshot(
        instrument_id=BTC,
        source="bitvavo",
        timeframe=TimeFrame.M1,
        open_time=OPEN,
        close_time=CLOSE,
        segment_start=OPEN - timedelta(minutes=8),
        bars_in_segment=9,
        gap_before=False,
        ema_9=Decimal("100.0100"),
    )
    warming = MarketScanResult(
        target=ScanTarget(instrument_id=BTC, source="bitvavo", timeframe=TimeFrame.M1),
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.WARMING_UP,
        reasons=(ScanReason.WARMING_UP,),
        candle=candle,
        indicators=indicator,
        calculation=CalculationMetadata(
            warmup_intervals=250,
            requested_warmup_start=OPEN - timedelta(minutes=250),
            calculation_start=OPEN - timedelta(minutes=11),
            warmup_candle_count=10,
            settings=DEFAULT_INDICATOR_SETTINGS,
        ),
        gaps=(
            CandleGap(
                timeframe=TimeFrame.M1,
                previous_close_time=OPEN - timedelta(minutes=9),
                next_open_time=OPEN - timedelta(minutes=8),
                missing_intervals=1,
            ),
        ),
    )
    failure = MarketScanResult(
        target=ScanTarget(instrument_id=ETH, source="bitvavo", timeframe=TimeFrame.M1),
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.ERROR,
        reasons=(ScanReason.DATABASE_ERROR,),
    )
    enabled_scanner._record(
        ScanRun(
            scan_id=uuid4(),
            scanner_version="1",
            as_of=NOW,
            started_at=NOW,
            finished_at=NOW,
            duration_ms=0,
            outcome=ScanRunOutcome.PARTIAL,
            expected_count=2,
            processed_count=2,
            ready_count=0,
            error_count=1,
            results=(warming, failure),
        )
    )

    response = await client.get("/api/v1/scanner/results")
    assert response.status_code == 200
    body = response.json()
    assert body["run"]["outcome"] == "partial"
    assert body["run"]["results"][0]["candle"]["close"] == "100.0100"
    assert body["run"]["results"][0]["indicators"]["ema_9"] == "100.0100"
    assert body["run"]["results"][0]["calculation"]["warmup_intervals"] == 250
    assert body["run"]["results"][0]["gaps"][0]["missing_intervals"] == 1
    assert body["run"]["results"][1]["reasons"] == ["database_error"]
    assert body["current_ready_targets"] == []

    enabled_scanner._record(
        ScanRun(
            scan_id=uuid4(),
            scanner_version="1",
            as_of=NOW,
            started_at=NOW,
            finished_at=NOW,
            duration_ms=0,
            outcome=ScanRunOutcome.FAILED,
            reasons=(ScanReason.UNEXPECTED_ERROR,),
            expected_count=1,
            processed_count=1,
            ready_count=0,
            error_count=1,
            results=(failure,),
        )
    )
    failed_response = await client.get("/api/v1/scanner/results")
    assert failed_response.status_code == 200
    assert failed_response.json()["run"]["outcome"] == "failed"


async def test_validity_reason_does_not_change_the_historical_api_result(
    client: AsyncClient, enabled_scanner: ScannerRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = MarketScanResult(
        target=ScanTarget(instrument_id=BTC, source="bitvavo", timeframe=TimeFrame.M1),
        provider_market="BTC-EUR",
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.READY,
    )
    monkeypatch.setattr(
        enabled_scanner._service,
        "integrity_reasons",
        MagicMock(return_value=(ScanReason.CORRECTIONS_OBSERVED,)),
    )
    enabled_scanner._record(
        ScanRun(
            scan_id=uuid4(),
            scanner_version="1",
            as_of=NOW,
            started_at=NOW,
            finished_at=NOW,
            duration_ms=0,
            outcome=ScanRunOutcome.COMPLETED,
            expected_count=1,
            processed_count=1,
            ready_count=1,
            error_count=0,
            results=(result,),
        )
    )

    response = await client.get("/api/v1/scanner/results")
    assert response.status_code == 200
    body = response.json()
    assert body["run"]["results"][0]["outcome"] == "ready"
    assert "corrections_observed" in body["validity"][0]["reasons"]
    assert body["current_ready_targets"] == []
