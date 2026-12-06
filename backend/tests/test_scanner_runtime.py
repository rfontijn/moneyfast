import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.scanner import scanner_results
from app.domain.market import (
    DataQuality,
    DataQualityStatus,
    InstrumentId,
    OHLCVCandle,
    TimeFrame,
)
from app.indicators.models import IndicatorSnapshot
from app.indicators.service import CalculationMetadata
from app.indicators.settings import DEFAULT_INDICATOR_SETTINGS
from app.market_data.candles.events import GapReason, IntervalOutcome
from app.market_data.candles.status import (
    CandleAggregationStatus,
    GapStatus,
    PersistenceStatus,
    SeriesStatus,
    TimeFrameCounters,
    TimeFrameStatus,
)
from app.market_data.channels import MarketDataChannel
from app.market_data.events import TradeStreamState
from app.market_data.status import (
    ChannelStatus,
    ConnectionState,
    MarketDiagnostics,
    MarketStatus,
    ProviderDiagnostics,
    ProviderStatus,
    SubscriptionState,
)
from app.scanner.assessment import IntegrityTracker, MarketDataSnapshot, observe_feed
from app.scanner.models import (
    MarketScanResult,
    ScannerState,
    ScanOutcome,
    ScanReason,
    ScanRun,
    ScanRunOutcome,
    ScanTarget,
)
from app.scanner.runtime import ScannerRuntime, _next_tick
from app.scanner.service import ScannerRunCancelled, ScannerService

pytestmark = pytest.mark.asyncio

OPEN = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=1)
NOW = CLOSE + timedelta(seconds=12)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))


def empty_run(outcome: ScanRunOutcome = ScanRunOutcome.COMPLETED) -> ScanRun:
    return ScanRun(
        scan_id=uuid4(),
        scanner_version="1",
        as_of=NOW,
        started_at=NOW,
        finished_at=NOW,
        duration_ms=0,
        outcome=outcome,
        reasons=(ScanReason.SCAN_CANCELLED,) if outcome is ScanRunOutcome.CANCELLED else (),
        expected_count=0,
        processed_count=0,
        ready_count=0,
        error_count=0,
        results=(),
    )


def fake_service() -> MagicMock:
    service = MagicMock(spec=ScannerService)
    service.targets = ()
    service.settlement_delay = timedelta(seconds=12)
    service.now.return_value = NOW
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(), candles=None
    )
    service.integrity_reasons.side_effect = IntegrityTracker().assess
    service.scan = AsyncMock(return_value=empty_run())
    return service


def ready_run_and_feed() -> tuple[ScanRun, MarketDataSnapshot]:
    target = ScanTarget(instrument_id=BTC, source="bitvavo", timeframe=TimeFrame.M1)
    candle = OHLCVCandle(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        source="bitvavo",
        open_time=OPEN,
        close_time=CLOSE,
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100.5"),
        volume=Decimal("2"),
        is_final=True,
    )
    indicator = IndicatorSnapshot(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        source="bitvavo",
        open_time=OPEN,
        close_time=CLOSE,
        segment_start=OPEN - timedelta(minutes=49),
        bars_in_segment=50,
        gap_before=False,
        ema_9=Decimal("1"),
        ema_20=Decimal("1"),
        ema_50=Decimal("1"),
        rsi_14=Decimal("1"),
        macd_line=Decimal("1"),
        macd_signal=Decimal("1"),
        macd_histogram=Decimal("1"),
        atr_14=Decimal("1"),
        bollinger_upper=Decimal("1"),
        bollinger_middle=Decimal("1"),
        bollinger_lower=Decimal("1"),
        volume_sma_20=Decimal("1"),
    )
    quality = DataQuality(status=DataQualityStatus.CURRENT)
    provider = ProviderStatus(
        source="bitvavo",
        state=ConnectionState.CONNECTED,
        connected_since=OPEN - timedelta(hours=1),
        last_message_at=NOW,
        last_subscription_at=OPEN - timedelta(hours=1),
        reconnect_count=0,
        last_error=None,
        next_reconnect_at=None,
        markets=(
            MarketStatus(
                external_id="BTC-EUR",
                instrument_id=BTC,
                subscription=SubscriptionState.SUBSCRIBED,
                order_book=None,
                channels=(
                    ChannelStatus(
                        channel=MarketDataChannel.TRADES,
                        last_event_at=NOW,
                        last_received_at=NOW,
                        quality=quality,
                    ),
                ),
                diagnostics=MarketDiagnostics(),
            ),
        ),
        diagnostics=ProviderDiagnostics(),
    )
    frame = TimeFrameStatus(
        timeframe=TimeFrame.M1,
        quality=quality,
        next_open_time=CLOSE,
        last_outcome=IntervalOutcome.FINALIZED,
        last_finalized=candle,
        open_candles=(),
        recent_gaps=(),
        counters=TimeFrameCounters(),
    )
    aggregation = CandleAggregationStatus(
        timeframes=(TimeFrame.M1,),
        allowed_lateness_seconds=5,
        dropped_input_events=0,
        observation_stalls=0,
        last_observation_stall_at=None,
        series=(
            SeriesStatus(
                instrument_id=BTC,
                source="bitvavo",
                stream_state=TradeStreamState.LIVE,
                coverage_start=OPEN - timedelta(hours=1),
                last_interruption=None,
                trades=0,
                duplicate_trades=0,
                invalid_trades=0,
                timeframes=(frame,),
            ),
        ),
        persistence=PersistenceStatus(
            pending=0,
            persisted=1,
            duplicates=0,
            rejected=0,
            dropped=0,
            failed_attempts=0,
            last_error=None,
            last_flush_at=NOW,
        ),
        pending_input_events=0,
        unhandled_dropped_input_events=0,
    )
    feed = MarketDataSnapshot(captured_at=NOW, providers=(provider,), candles=aggregation)
    observation, reasons, _ = observe_feed(target, "BTC-EUR", OPEN, CLOSE, feed)
    assert reasons == ()
    result = MarketScanResult(
        target=target,
        provider_market="BTC-EUR",
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.READY,
        candle=candle,
        indicators=indicator,
        feed_before=observation,
        feed_after=observation,
        calculation=CalculationMetadata(
            warmup_intervals=250,
            requested_warmup_start=OPEN - timedelta(minutes=250),
            calculation_start=OPEN - timedelta(minutes=49),
            warmup_candle_count=49,
            settings=DEFAULT_INDICATOR_SETTINGS,
        ),
    )
    run = ScanRun(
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
    return run, feed


async def test_disabled_runtime_never_starts_scanning() -> None:
    service = fake_service()
    runtime = ScannerRuntime(False, service)
    await runtime.start()
    await runtime.stop()

    assert runtime.status().state is ScannerState.DISABLED
    service.scan.assert_not_awaited()


async def test_start_is_idempotent_and_overlapping_ticks_are_skipped() -> None:
    service = fake_service()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def scan() -> ScanRun:
        entered.set()
        await release.wait()
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await runtime.start()
        await runtime._run_once()

        assert service.scan.await_count == 1
        assert runtime.status().skipped_ticks == 1
        release.set()
        await asyncio.sleep(0)
        assert runtime.status().last_outcome is ScanRunOutcome.COMPLETED
    finally:
        release.set()
        await runtime.stop()
    assert runtime.status().state is ScannerState.STOPPED


async def test_scanner_can_start_stop_start_without_a_leaked_scheduler() -> None:
    service = fake_service()
    runtime = ScannerRuntime(True, service)

    await runtime.start()
    await asyncio.sleep(0)
    first = runtime._task
    await runtime.stop()
    await runtime.start()
    await asyncio.sleep(0)
    second = runtime._task
    await runtime.stop()

    assert first is not None and second is not None and first is not second
    assert first.done() and second.done()
    assert service.scan.await_count == 2
    assert runtime.status().state is ScannerState.STOPPED


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (CLOSE + timedelta(seconds=11), CLOSE + timedelta(seconds=12)),
        (CLOSE + timedelta(seconds=12), CLOSE + timedelta(seconds=72)),
        (CLOSE + timedelta(seconds=13), CLOSE + timedelta(seconds=72)),
    ],
)
async def test_ticks_align_to_utc_minute_and_settlement(
    start: datetime, expected: datetime
) -> None:
    assert _next_tick(start, timedelta(minutes=1), timedelta(seconds=12)) == expected


async def test_first_scan_is_immediate_and_next_run_uses_the_minute_boundary() -> None:
    service = fake_service()
    service.now.return_value = CLOSE + timedelta(seconds=11)
    finished = asyncio.Event()

    async def scan() -> ScanRun:
        finished.set()
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime.start()
    try:
        await asyncio.wait_for(finished.wait(), timeout=5)
        await asyncio.sleep(0)
        assert service.scan.await_count == 1
        assert runtime.status().next_run_at == CLOSE + timedelta(seconds=12)
    finally:
        await runtime.stop()


async def test_overdue_run_has_no_invented_next_run_time() -> None:
    service = fake_service()
    clock = [CLOSE + timedelta(seconds=11)]
    service.now.side_effect = lambda: clock[0]
    entered = asyncio.Event()
    release = asyncio.Event()
    caught_up = asyncio.Event()
    calls = 0

    async def scan() -> ScanRun:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        else:
            caught_up.set()
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        clock[0] = CLOSE + timedelta(seconds=13)
        assert runtime.status().next_run_at is None
        release.set()
        await asyncio.wait_for(caught_up.wait(), timeout=5)
        await asyncio.sleep(0)
        assert calls == 2
        assert runtime.status().next_run_at == CLOSE + timedelta(seconds=72)
    finally:
        release.set()
        await runtime.stop()


async def test_overrun_performs_one_catchup_and_skips_further_missed_ticks() -> None:
    service = fake_service()
    clock = [CLOSE + timedelta(seconds=11)]
    service.now.side_effect = lambda: clock[0]
    starts: list[datetime] = []
    finished = asyncio.Event()

    async def scan() -> ScanRun:
        starts.append(clock[0])
        if len(starts) == 1:
            clock[0] += timedelta(seconds=62)
        else:
            clock[0] += timedelta(seconds=121)
            finished.set()
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime.start()
    try:
        await asyncio.wait_for(finished.wait(), timeout=5)
        await asyncio.sleep(0)
        assert starts == [CLOSE + timedelta(seconds=11), CLOSE + timedelta(seconds=73)]
        assert service.scan.await_count == 2
        assert runtime.status().skipped_ticks == 3
        assert runtime.status().next_run_at == CLOSE + timedelta(seconds=252)
    finally:
        await runtime.stop()
    assert runtime.status().next_run_at is None


async def test_enabled_runtime_rejects_an_excessive_settlement_delay() -> None:
    service = fake_service()
    service.settlement_delay = timedelta(seconds=60, microseconds=1)
    with pytest.raises(ValueError, match="candle age"):
        ScannerRuntime(True, service)
    assert ScannerRuntime(False, service).status().state is ScannerState.DISABLED


async def test_stop_publishes_cancelled_run_without_marking_success() -> None:
    service = fake_service()
    entered = asyncio.Event()
    blocked = asyncio.Event()
    cancelled_run = empty_run(ScanRunOutcome.CANCELLED)

    async def scan() -> ScanRun:
        entered.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError as exc:
            raise ScannerRunCancelled(cancelled_run) from exc
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        await runtime.stop()

    assert runtime.status().last_outcome is ScanRunOutcome.CANCELLED
    assert runtime.status().last_error == ScanReason.SCAN_CANCELLED.value
    assert runtime.status().state is ScannerState.STOPPED


async def test_runtime_failure_does_not_fall_back_to_previous_success() -> None:
    service = fake_service()
    service.scan = AsyncMock(side_effect=[empty_run(), RuntimeError("test failure")])
    runtime = ScannerRuntime(True, service)
    await runtime._run_once()
    assert runtime.results() is not None
    await runtime._run_once()

    assert runtime.results() is None
    assert runtime.status().last_error == "RuntimeError"


async def test_failure_remains_reported_while_the_next_run_is_in_progress() -> None:
    service = fake_service()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def scan() -> ScanRun:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("test failure")
        entered.set()
        await release.wait()
        return empty_run()

    service.scan = AsyncMock(side_effect=scan)
    runtime = ScannerRuntime(True, service)
    await runtime._run_once()
    assert runtime.status().last_error == "RuntimeError"

    running = asyncio.create_task(runtime._run_once())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert runtime.status().state is ScannerState.RUNNING
        assert runtime.status().last_error == "RuntimeError"
        with pytest.raises(HTTPException) as failure:
            await scanner_results(runtime)
        assert failure.value.status_code == 503
        detail: object = failure.value.detail
        assert isinstance(detail, dict)
        assert detail == {"code": "last_scan_failed"}
    finally:
        release.set()
        await running

    assert runtime.status().last_error is None
    assert runtime.results() is not None


async def test_results_recheck_time_and_current_feed() -> None:
    run, feed = ready_run_and_feed()
    service = fake_service()
    service.market_snapshot.return_value = feed
    runtime = ScannerRuntime(True, service)
    runtime._record(run)

    current = runtime.results()
    assert current is not None
    assert current.current_ready_targets == (run.results[0].target,)

    provider = feed.providers[0]
    market = provider.markets[0]
    trade = market.channels[0].model_copy(
        update={"quality": DataQuality(status=DataQualityStatus.STALE)}
    )
    stale_market = market.model_copy(update={"channels": (trade,)})
    stale_provider = provider.model_copy(update={"markets": (stale_market,)})
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(stale_provider,), candles=feed.candles
    )
    stale = runtime.results()
    assert stale is not None and stale.current_ready_targets == ()
    assert ScanReason.TRADES_STALE in stale.validity[0].reasons

    reconnected = provider.model_copy(update={"reconnect_count": 1, "connected_since": NOW})
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(reconnected,), candles=feed.candles
    )
    changed = runtime.results()
    assert changed is not None and changed.current_ready_targets == ()
    assert ScanReason.FEED_CHANGED_SINCE_SCAN in changed.validity[0].reasons

    assert feed.candles is not None
    series = feed.candles.series[0]
    gap = GapStatus(
        open_time=OPEN,
        close_time=CLOSE,
        reason=GapReason.INCOMPLETE,
        observed_trades=0,
        detail=None,
    )
    frame = series.timeframes[0].model_copy(update={"recent_gaps": (gap,)})
    changed_series = series.model_copy(update={"timeframes": (frame,)})
    changed_candles = feed.candles.model_copy(update={"series": (changed_series,)})
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=feed.providers, candles=changed_candles
    )
    conflicting = runtime.results()
    assert conflicting is not None and conflicting.current_ready_targets == ()
    assert ScanReason.CANDLE_GAP_CONFLICT in conflicting.validity[0].reasons

    service.market_snapshot.return_value = feed
    service.now.return_value = NOW + timedelta(seconds=121)
    old = runtime.results()
    assert old is not None and old.current_ready_targets == ()
    assert ScanReason.RESULT_TOO_OLD in old.validity[0].reasons
    assert ScanReason.TARGET_INTERVAL_CHANGED in old.validity[0].reasons

    service.now.return_value = NOW - timedelta(seconds=1)
    future = runtime.results()
    assert future is not None and future.current_ready_targets == ()
    assert ScanReason.RESULT_FROM_FUTURE in future.validity[0].reasons


@pytest.mark.parametrize(
    ("age", "reason"),
    [
        (timedelta(0), None),
        (timedelta(seconds=120), None),
        (timedelta(seconds=120, microseconds=1), ScanReason.CANDLE_TOO_OLD),
        (timedelta(microseconds=-1), ScanReason.CANDLE_FROM_FUTURE),
    ],
)
async def test_results_check_candle_age_independently_of_scan_age(
    age: timedelta, reason: ScanReason | None
) -> None:
    run, feed = ready_run_and_feed()
    service = fake_service()
    checked_at = CLOSE + age
    service.now.return_value = checked_at
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=checked_at, providers=feed.providers, candles=feed.candles
    )
    runtime = ScannerRuntime(True, service)
    runtime._record(run)

    current = runtime.results()
    assert current is not None
    assert current.age_seconds <= 120
    if reason is None:
        assert ScanReason.CANDLE_TOO_OLD not in current.validity[0].reasons
        assert ScanReason.CANDLE_FROM_FUTURE not in current.validity[0].reasons
    else:
        assert reason in current.validity[0].reasons
    assert current.run == run


async def test_results_recheck_exchange_timestamp_without_rewriting_run() -> None:
    run, feed = ready_run_and_feed()
    service = fake_service()
    provider = feed.providers[0]
    market = provider.markets[0]
    trade = market.channels[0].model_copy(
        update={"last_event_at": NOW - timedelta(seconds=120, microseconds=1)}
    )
    stale_market = market.model_copy(update={"channels": (trade,)})
    stale_provider = provider.model_copy(update={"markets": (stale_market,)})
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(stale_provider,), candles=feed.candles
    )
    runtime = ScannerRuntime(True, service)
    runtime._record(run)

    current = runtime.results()
    assert current is not None
    assert current.run == run
    assert current.current_ready_targets == ()
    assert ScanReason.TRADE_TIMESTAMP_TOO_OLD in current.validity[0].reasons


async def test_results_recheck_receipt_timestamp_without_rewriting_run() -> None:
    run, feed = ready_run_and_feed()
    service = fake_service()
    provider = feed.providers[0]
    market = provider.markets[0]
    trade = market.channels[0].model_copy(
        update={"last_received_at": NOW - timedelta(seconds=120, microseconds=1)}
    )
    stale_market = market.model_copy(update={"channels": (trade,)})
    stale_provider = provider.model_copy(update={"markets": (stale_market,)})
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(stale_provider,), candles=feed.candles
    )
    runtime = ScannerRuntime(True, service)
    runtime._record(run)

    current = runtime.results()

    assert current is not None
    assert current.run == run
    historical_feed = current.run.results[0].feed_before
    assert historical_feed is not None
    assert historical_feed.trade_last_received_at == NOW
    assert current.current_ready_targets == ()
    assert current.validity[0].reasons.count(ScanReason.TRADES_STALE) == 1
