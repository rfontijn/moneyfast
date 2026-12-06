"""Signal recorder tests without a database, network or clock."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Self, cast
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
from app.infrastructure.persistence.signal_repository import SignalInsertResult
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
from app.scanner.runtime import ScannerRuntime
from app.scanner.service import ScannerService
from app.signals import Signal, SignalEngine
from app.signals.recorder import SignalRecorder
from app.strategies import EmaTrendRsiStrategy

pytestmark = pytest.mark.asyncio

OPEN = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=1)
NOW = CLOSE + timedelta(seconds=12)
SCAN_1 = UUID("00000000-0000-4000-8000-0000000000a1")
SCAN_2 = UUID("00000000-0000-4000-8000-0000000000a2")
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))


class FakeTransaction:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __aenter__(self) -> Self:
        self._log.append("begin")
        return self

    async def __aexit__(self, exc_type: object, *_: object) -> None:
        self._log.append("rollback" if exc_type is not None else "commit")


class FakeSession:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        self._log.append("close")

    def begin(self) -> FakeTransaction:
        return FakeTransaction(self._log)


class FakeStore:
    """Records ``add_signals`` calls in place of the database repository."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Signal, ...], UUID]] = []
        self.error: Exception | None = None
        self.log: list[str] = []

    def repository(self, session: object) -> "FakeStore":
        return self

    async def add_signals(self, signals: Sequence[Signal], scan_id: UUID) -> SignalInsertResult:
        self.calls.append((tuple(signals), scan_id))
        if self.error is not None:
            raise self.error
        return SignalInsertResult(inserted=len(signals), duplicates=0, rejected=0)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr("app.signals.recorder.SignalRepository", fake.repository)
    return fake


@pytest.fixture
def scanner() -> ScannerRuntime:
    service = MagicMock(spec=ScannerService)
    service.targets = ()
    service.settlement_delay = timedelta(seconds=12)
    service.now.return_value = NOW
    service.market_snapshot.return_value = MarketDataSnapshot(
        captured_at=NOW, providers=(), candles=None
    )
    return ScannerRuntime(True, service)


def make_recorder(
    scanner: ScannerRuntime, store: FakeStore, *, enabled: bool = True
) -> SignalRecorder:
    factory = cast(async_sessionmaker[AsyncSession], lambda: FakeSession(store.log))
    return SignalRecorder(scanner, factory, EmaTrendRsiStrategy(), SignalEngine(), enabled=enabled)


def scan_result(instrument_id: InstrumentId, macd_histogram: str = "0.5") -> MarketScanResult:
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
        macd_histogram=Decimal(macd_histogram),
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


def record_scan(
    scanner: ScannerRuntime,
    monkeypatch: pytest.MonkeyPatch,
    scan_id: UUID,
    entries: Sequence[tuple[MarketScanResult, bool]],
) -> None:
    """Record a run in the scanner; each entry says whether its target is still current."""
    run = ScanRun(
        scan_id=scan_id,
        scanner_version="1",
        as_of=NOW,
        started_at=NOW,
        finished_at=NOW,
        duration_ms=0,
        outcome=ScanRunOutcome.COMPLETED,
        expected_count=len(entries),
        processed_count=len(entries),
        ready_count=len(entries),
        error_count=0,
        results=tuple(result for result, _ in entries),
    )
    scanner._record(run)
    results = ScannerResults(
        run=run,
        checked_at=NOW,
        age_seconds=12.0,
        max_age_seconds=120,
        validity=tuple(
            TargetValidity(
                target=result.target,
                is_current=current,
                reasons=() if current else (ScanReason.RESULT_TOO_OLD,),
            )
            for result, current in entries
        ),
        current_ready_targets=tuple(result.target for result, current in entries if current),
    )
    monkeypatch.setattr(scanner, "results", MagicMock(return_value=results))


def events(caplog: pytest.LogCaptureFixture) -> list[str | None]:
    return [getattr(record, "event", None) for record in caplog.records]


async def test_new_scan_with_long_target_is_persisted(
    scanner: ScannerRuntime,
    store: FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.signals.recorder")
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])

    assert await make_recorder(scanner, store).poll_once() is True

    ((signals, scan_id),) = store.calls
    assert scan_id == SCAN_1
    assert [signal.instrument_id for signal in signals] == [BTC]
    assert signals[0].stop_loss == Decimal("102.0")
    assert store.log == ["begin", "commit", "close"]
    (persisted,) = [r for r in caplog.records if getattr(r, "event", None) == "signals.persisted"]
    assert getattr(persisted, "scan_id") == str(SCAN_1)
    assert (getattr(persisted, "inserted"), getattr(persisted, "duplicates")) == (1, 0)


async def test_same_scan_is_attempted_once(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])
    recorder = make_recorder(scanner, store)

    assert await recorder.poll_once() is True
    assert await recorder.poll_once() is False

    assert len(store.calls) == 1


async def test_scan_without_results_is_skipped(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])
    monkeypatch.setattr(scanner, "results", MagicMock(return_value=None))
    recorder = make_recorder(scanner, store)

    # Without results there is no scan identity to process or mark.
    assert await recorder.poll_once() is False
    assert await recorder.poll_once() is False

    assert store.calls == []
    assert store.log == []


async def test_scan_id_comes_from_the_results(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])
    # The status reports a newer scan id than the results it belongs to.
    newer = scanner.status().model_copy(update={"last_scan_id": SCAN_2})
    monkeypatch.setattr(scanner, "status", MagicMock(return_value=newer))
    recorder = make_recorder(scanner, store)

    assert await recorder.poll_once() is True
    assert await recorder.poll_once() is False

    assert [scan_id for _, scan_id in store.calls] == [SCAN_1]


@pytest.mark.parametrize("failing", ["status", "results"])
async def test_scanner_errors_are_logged_and_polling_continues(
    scanner: ScannerRuntime,
    store: FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.signals.recorder")
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])
    working = getattr(scanner, failing)
    monkeypatch.setattr(
        scanner, failing, MagicMock(side_effect=[RuntimeError("secret-looking payload"), working()])
    )
    recorder = make_recorder(scanner, store)

    assert await recorder.poll_once() is False
    assert await recorder.poll_once() is True

    (failed,) = [r for r in caplog.records if getattr(r, "event", None) == "signals.poll_failed"]
    assert getattr(failed, "error_type") == "RuntimeError"
    assert "secret-looking payload" not in failed.getMessage()
    assert failed.exc_info is None
    assert [scan_id for _, scan_id in store.calls] == [SCAN_1]


async def test_loop_keeps_polling_after_a_failure(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])
    working = scanner.status()
    monkeypatch.setattr(
        scanner, "status", MagicMock(side_effect=[RuntimeError("boom"), working, working])
    )
    recorder = make_recorder(scanner, store)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    recorder._sleep = fake_sleep

    with pytest.raises(asyncio.CancelledError):
        await recorder._run()

    assert sleeps == [1.0, 1.0, 1.0]
    assert [scan_id for _, scan_id in store.calls] == [SCAN_1]


async def test_stop_after_a_failed_task_does_not_raise(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = make_recorder(scanner, store)

    async def failing_run(stop_event: asyncio.Event) -> None:
        raise RuntimeError("task failure")

    monkeypatch.setattr(recorder, "_run", failing_run)
    await recorder.start()
    task = recorder._task
    assert task is not None
    await asyncio.wait({task})
    assert recorder.running is False

    await recorder.stop()
    await recorder.stop()

    assert recorder._task is None


async def test_no_signal_and_not_current_targets_are_not_inserted(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_scan(
        scanner,
        monkeypatch,
        SCAN_1,
        [(scan_result(BTC, macd_histogram="-0.1"), True), (scan_result(ETH), False)],
    )

    assert await make_recorder(scanner, store).poll_once() is True

    assert store.calls == []
    assert store.log == []


async def test_without_scan_nothing_is_attempted(scanner: ScannerRuntime, store: FakeStore) -> None:
    assert await make_recorder(scanner, store).poll_once() is False
    assert store.calls == []


async def test_failure_is_logged_not_retried_and_next_scan_is_processed(
    scanner: ScannerRuntime,
    store: FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.signals.recorder")
    recorder = make_recorder(scanner, store)
    store.error = RuntimeError("secret-looking payload")
    record_scan(scanner, monkeypatch, SCAN_1, [(scan_result(BTC), True)])

    assert await recorder.poll_once() is True
    assert await recorder.poll_once() is False

    (failed,) = [r for r in caplog.records if getattr(r, "event", None) == "signals.persist_failed"]
    assert getattr(failed, "error_type") == "RuntimeError"
    assert getattr(failed, "scan_id") == str(SCAN_1)
    assert "secret-looking payload" not in failed.getMessage()
    assert failed.exc_info is None
    assert store.log == ["begin", "rollback", "close"]
    assert len(store.calls) == 1

    store.error = None
    record_scan(scanner, monkeypatch, SCAN_2, [(scan_result(BTC), True)])
    assert await recorder.poll_once() is True
    assert [scan_id for _, scan_id in store.calls] == [SCAN_1, SCAN_2]
    assert events(caplog).count("signals.persisted") == 1


async def test_disabled_recorder_starts_no_task(scanner: ScannerRuntime, store: FakeStore) -> None:
    recorder = make_recorder(scanner, store, enabled=False)

    await recorder.start()

    assert recorder.running is False
    assert recorder._task is None
    await recorder.stop()


async def test_stop_finishes_cleanly_and_is_idempotent(
    scanner: ScannerRuntime, store: FakeStore
) -> None:
    recorder = make_recorder(scanner, store)

    await recorder.start()
    task = recorder._task
    await recorder.start()
    assert recorder._task is task
    assert recorder.running is True

    await recorder.stop()
    await recorder.stop()

    assert task is not None
    assert task.done()
    assert not task.cancelled()
    assert recorder.running is False


async def test_recorder_can_restart_without_a_duplicate_task(
    scanner: ScannerRuntime, store: FakeStore
) -> None:
    recorder = make_recorder(scanner, store)

    await recorder.start()
    first = recorder._task
    await recorder.stop()
    await recorder.start()
    second = recorder._task
    await recorder.stop()

    assert first is not None and second is not None
    assert first is not second
    assert first.done() and second.done()


async def test_stop_waits_for_an_in_flight_poll(
    scanner: ScannerRuntime, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = make_recorder(scanner, store)
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_poll() -> bool:
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(recorder, "poll_once", blocked_poll)
    await recorder.start()
    await entered.wait()
    stopping = asyncio.create_task(recorder.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await stopping
    assert recorder._task is None


async def test_poll_interval_must_be_positive(scanner: ScannerRuntime, store: FakeStore) -> None:
    factory = cast(async_sessionmaker[AsyncSession], lambda: FakeSession(store.log))
    with pytest.raises(ValueError, match="poll interval"):
        SignalRecorder(
            scanner,
            factory,
            EmaTrendRsiStrategy(),
            SignalEngine(),
            enabled=True,
            poll_interval_seconds=0,
        )
