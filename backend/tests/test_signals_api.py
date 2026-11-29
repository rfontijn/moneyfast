from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
from app.scanner.assessment import MarketDataSnapshot
from app.scanner.models import (
    MarketScanResult,
    ScannerResults,
    ScanOutcome,
    ScanReason,
    ScanRun,
    ScanRunOutcome,
    ScanTarget,
    TargetValidity,
)
from app.scanner.runtime import ScannerRuntime, get_scanner
from app.scanner.service import ScannerService

pytestmark = pytest.mark.asyncio

OPEN = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=1)
NOW = CLOSE + timedelta(seconds=12)
SCAN_ID = UUID("00000000-0000-4000-8000-0000000000aa")
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
ENDPOINTS = ("/api/v1/signals/latest", "/api/v1/scanner/results")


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


def scan_result(instrument_id: InstrumentId) -> MarketScanResult:
    candle = OHLCVCandle(
        instrument_id=instrument_id,
        source="bitvavo",
        timeframe=TimeFrame.M1,
        open_time=OPEN,
        close_time=CLOSE,
        open=Decimal("105"),
        high=Decimal("105.5"),
        low=Decimal("104.5"),
        close=Decimal("105"),
        volume=Decimal("12"),
        is_final=True,
    )
    snapshot = IndicatorSnapshot(
        instrument_id=instrument_id,
        source="bitvavo",
        timeframe=TimeFrame.M1,
        open_time=OPEN,
        close_time=CLOSE,
        segment_start=OPEN - timedelta(minutes=99),
        bars_in_segment=100,
        gap_before=False,
        ema_9=Decimal("104"),
        ema_20=Decimal("103"),
        ema_50=Decimal("100"),
        rsi_14=Decimal("60"),
        macd_histogram=Decimal("0.5"),
        volume_sma_20=Decimal("10"),
        atr_14=Decimal("2"),
    )
    return MarketScanResult(
        target=ScanTarget(instrument_id=instrument_id, source="bitvavo", timeframe=TimeFrame.M1),
        provider_market="TEST-EUR",
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.READY,
        candle=candle,
        indicators=snapshot,
    )


def scanner_results() -> ScannerResults:
    """BTC is current and LONG; ETH is no longer current."""
    current, stale = scan_result(BTC), scan_result(ETH)
    run = ScanRun(
        scan_id=SCAN_ID,
        scanner_version="1",
        as_of=NOW,
        started_at=NOW,
        finished_at=NOW,
        duration_ms=0,
        outcome=ScanRunOutcome.COMPLETED,
        expected_count=2,
        processed_count=2,
        ready_count=2,
        error_count=0,
        results=(current, stale),
    )
    return ScannerResults(
        run=run,
        checked_at=NOW,
        age_seconds=12.0,
        max_age_seconds=120,
        validity=(
            TargetValidity(target=current.target, is_current=True, reasons=()),
            TargetValidity(
                target=stale.target, is_current=False, reasons=(ScanReason.RESULT_TOO_OLD,)
            ),
        ),
        current_ready_targets=(current.target,),
    )


async def test_disabled_scanner_returns_503_for_both_endpoints(client: AsyncClient) -> None:
    for endpoint in ENDPOINTS:
        response = await client.get(endpoint)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "scanner_disabled"
    schema = (await client.get("/openapi.json")).json()
    assert "/api/v1/signals/latest" in schema["paths"]
    assert "LatestSignals" in schema["components"]["schemas"]


async def test_enabled_scanner_without_run_returns_503(
    client: AsyncClient, enabled_scanner: ScannerRuntime
) -> None:
    for endpoint in ENDPOINTS:
        response = await client.get(endpoint)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "no_scan_available"


async def test_failed_last_scan_returns_503(
    client: AsyncClient, enabled_scanner: ScannerRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        enabled_scanner._service, "scan", AsyncMock(side_effect=RuntimeError("test failure"))
    )
    await enabled_scanner._run_once()

    for endpoint in ENDPOINTS:
        response = await client.get(endpoint)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "last_scan_failed"


async def test_latest_signals_for_current_targets_with_decimal_strings(
    client: AsyncClient, enabled_scanner: ScannerRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(enabled_scanner, "results", MagicMock(return_value=scanner_results()))

    response = await client.get("/api/v1/signals/latest")

    assert response.status_code == 200
    body = response.json()
    assert body["scan_id"] == str(SCAN_ID)
    assert (body["strategy_id"], body["strategy_version"]) == ("ema_trend_rsi", "1.0.0")
    signal_item, stale_item = body["items"]
    assert signal_item["target"]["instrument_id"] == str(BTC)
    assert signal_item["status"] == "signal"
    assert signal_item["reasons"] == ["signal_generated"]
    assert signal_item["evaluation"]["direction"] == "long"
    assert signal_item["evaluation"]["config"]["rsi_min"] == "50"
    signal = signal_item["signal"]
    assert signal["reference_entry_price"] == "105"
    assert signal["risk_per_unit"] == "3.0"
    assert signal["stop_loss"] == "102.0"
    assert signal["take_profit"] == "111.00"
    assert signal["technical_score"] == "87"
    assert signal["score_components"] == {"trend": "1", "volume": "0.6", "rsi": "1"}
    assert signal["supporting_indicators"][0] == ["ema_9", "104"]
    assert signal["strategy_config"]["exit_rsi"] == "75"
    assert signal["signal_config"] == {"atr_stop_multiplier": "1.5", "reward_risk_ratio": "2.0"}
    assert stale_item["target"]["instrument_id"] == str(ETH)
    assert stale_item["status"] == "not_current"
    assert stale_item["reasons"] == ["result_too_old"]
    assert stale_item["evaluation"] is None
    assert stale_item["signal"] is None


async def test_scanner_results_are_unchanged(
    client: AsyncClient, enabled_scanner: ScannerRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = scanner_results()
    monkeypatch.setattr(enabled_scanner, "results", MagicMock(return_value=results))

    response = await client.get("/api/v1/scanner/results")

    assert response.status_code == 200
    assert response.json() == results.model_dump(mode="json")
