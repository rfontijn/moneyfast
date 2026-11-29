"""Pure tests for building latest signals from scanner results (no database or clock)."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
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
from app.signals import SignalEngine
from app.signals.latest import LatestSignalStatus, build_latest_signals
from app.strategies import (
    EmaTrendRsiStrategy,
    StrategyConfig,
    StrategyDirection,
    StrategyEvaluation,
    StrategyInput,
)

OPEN = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=1)
NOW = CLOSE + timedelta(seconds=12)
SCAN_ID = UUID("00000000-0000-4000-8000-0000000000aa")
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOL = InstrumentId(UUID("00000000-0000-4000-8000-000000000003"))
SOURCE = "bitvavo"


class RecordingStrategy:
    """Delegates to ``ema_trend_rsi`` and records every evaluated input."""

    def __init__(self) -> None:
        self._inner = EmaTrendRsiStrategy()
        self.calls: list[StrategyInput] = []

    @property
    def strategy_id(self) -> str:
        return self._inner.strategy_id

    @property
    def version(self) -> str:
        return self._inner.version

    @property
    def supported_timeframes(self) -> tuple[TimeFrame, ...]:
        return self._inner.supported_timeframes

    @property
    def required_indicators(self) -> tuple[str, ...]:
        return self._inner.required_indicators

    @property
    def config(self) -> StrategyConfig:
        return self._inner.config

    def evaluate(self, strategy_input: StrategyInput) -> StrategyEvaluation:
        self.calls.append(strategy_input)
        return self._inner.evaluate(strategy_input)


def make_result(
    instrument_id: InstrumentId,
    *,
    macd_histogram: Decimal = Decimal("0.5"),
    atr_14: Decimal = Decimal("2"),
    with_candle: bool = True,
    with_indicators: bool = True,
) -> MarketScanResult:
    candle = OHLCVCandle(
        instrument_id=instrument_id,
        source=SOURCE,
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
        source=SOURCE,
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
        macd_histogram=macd_histogram,
        volume_sma_20=Decimal("10"),
        atr_14=atr_14,
    )
    return MarketScanResult(
        target=ScanTarget(instrument_id=instrument_id, source=SOURCE, timeframe=TimeFrame.M1),
        provider_market="TEST-EUR",
        expected_open_time=OPEN,
        expected_close_time=CLOSE,
        outcome=ScanOutcome.READY,
        candle=candle if with_candle else None,
        indicators=snapshot if with_indicators else None,
    )


def make_results(
    entries: Sequence[tuple[MarketScanResult, tuple[ScanReason, ...]]],
) -> ScannerResults:
    """Scanner results whose validity reasons are given per run result; none means current."""
    run = ScanRun(
        scan_id=SCAN_ID,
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
    return ScannerResults(
        run=run,
        checked_at=NOW,
        age_seconds=0.0,
        max_age_seconds=120,
        validity=tuple(
            TargetValidity(target=result.target, is_current=not reasons, reasons=reasons)
            for result, reasons in entries
        ),
        current_ready_targets=tuple(result.target for result, reasons in entries if not reasons),
    )


def test_long_target_gives_signal() -> None:
    latest = build_latest_signals(
        make_results([(make_result(BTC), ())]), EmaTrendRsiStrategy(), SignalEngine()
    )

    assert latest.scan_id == SCAN_ID
    assert latest.as_of == NOW
    assert latest.checked_at == NOW
    assert (latest.strategy_id, latest.strategy_version) == ("ema_trend_rsi", "1.0.0")
    (item,) = latest.items
    assert item.status is LatestSignalStatus.SIGNAL
    assert item.reasons == ("signal_generated",)
    assert item.evaluation is not None
    assert item.evaluation.direction is StrategyDirection.LONG
    assert item.signal is not None
    assert item.signal.stop_loss == Decimal("102.0")


def test_direction_none_gives_no_signal() -> None:
    results = make_results([(make_result(BTC, macd_histogram=Decimal("-0.1")), ())])

    (item,) = build_latest_signals(results, EmaTrendRsiStrategy(), SignalEngine()).items

    assert item.status is LatestSignalStatus.NO_SIGNAL
    assert item.reasons == ("direction_none",)
    assert item.evaluation is not None
    assert item.signal is None


def test_not_current_target_is_not_evaluated() -> None:
    strategy = RecordingStrategy()
    reasons = (ScanReason.RESULT_TOO_OLD, ScanReason.TRADES_STALE)

    (item,) = build_latest_signals(
        make_results([(make_result(BTC), reasons)]), strategy, SignalEngine()
    ).items

    assert item.status is LatestSignalStatus.NOT_CURRENT
    assert item.reasons == ("result_too_old", "trades_stale")
    assert item.evaluation is None
    assert item.signal is None
    assert strategy.calls == []


@pytest.mark.parametrize(("with_candle", "with_indicators"), [(False, True), (True, False)])
def test_current_target_without_scan_data_is_not_current(
    with_candle: bool, with_indicators: bool
) -> None:
    strategy = RecordingStrategy()
    result = make_result(BTC, with_candle=with_candle, with_indicators=with_indicators)

    (item,) = build_latest_signals(make_results([(result, ())]), strategy, SignalEngine()).items

    assert item.status is LatestSignalStatus.NOT_CURRENT
    assert item.reasons == ("scan_data_missing",)
    assert item.evaluation is None
    assert strategy.calls == []


def test_missing_scan_data_keeps_validity_reasons() -> None:
    result = make_result(BTC, with_candle=False)
    results = make_results([(result, (ScanReason.RESULT_NOT_READY,))])

    (item,) = build_latest_signals(results, EmaTrendRsiStrategy(), SignalEngine()).items

    assert item.status is LatestSignalStatus.NOT_CURRENT
    assert item.reasons == ("result_not_ready", "scan_data_missing")


def test_items_follow_run_order_deterministically() -> None:
    results = make_results(
        [
            (make_result(ETH), (ScanReason.RESULT_TOO_OLD,)),
            (make_result(BTC), ()),
            (make_result(SOL, macd_histogram=Decimal("-0.1")), ()),
        ]
    )
    strategy = EmaTrendRsiStrategy()
    engine = SignalEngine()

    first = build_latest_signals(results, strategy, engine)

    assert [item.target.instrument_id for item in first.items] == [ETH, BTC, SOL]
    assert [item.status for item in first.items] == [
        LatestSignalStatus.NOT_CURRENT,
        LatestSignalStatus.SIGNAL,
        LatestSignalStatus.NO_SIGNAL,
    ]
    assert build_latest_signals(results, strategy, engine) == first


def test_current_target_with_invalid_strategy_input_is_not_evaluated() -> None:
    strategy = RecordingStrategy()
    result = make_result(BTC)
    assert result.candle is not None
    open_candle = result.candle.model_copy(update={"is_final": False})
    results = make_results([(result.model_copy(update={"candle": open_candle}), ())])

    (item,) = build_latest_signals(results, strategy, SignalEngine()).items

    assert item.status is LatestSignalStatus.NOT_CURRENT
    assert item.reasons == ("strategy_input_invalid",)
    assert item.evaluation is None
    assert strategy.calls == []


def test_target_missing_from_current_ready_targets_is_not_current() -> None:
    strategy = RecordingStrategy()
    results = make_results([(make_result(BTC), ())]).model_copy(
        update={"current_ready_targets": ()}
    )

    (item,) = build_latest_signals(results, strategy, SignalEngine()).items

    assert item.status is LatestSignalStatus.NOT_CURRENT
    assert item.reasons == ("not_in_current_ready_targets",)
    assert strategy.calls == []


def test_validity_must_have_one_entry_per_result() -> None:
    results = make_results([(make_result(BTC), ())]).model_copy(update={"validity": ()})

    with pytest.raises(ValueError, match="one entry per run result"):
        build_latest_signals(results, EmaTrendRsiStrategy(), SignalEngine())


def test_validity_must_follow_the_run_order() -> None:
    results = make_results([(make_result(BTC), ()), (make_result(ETH), ())])
    reordered = results.model_copy(update={"validity": tuple(reversed(results.validity))})

    with pytest.raises(ValueError, match="order of the run results"):
        build_latest_signals(reordered, EmaTrendRsiStrategy(), SignalEngine())


def test_latest_signal_equals_the_rounded_engine_signal() -> None:
    result = make_result(BTC, atr_14=Decimal("1.234567890123456789012345"))
    assert result.candle is not None and result.indicators is not None
    strategy_input = StrategyInput(candle=result.candle, indicators=result.indicators)
    strategy = EmaTrendRsiStrategy()
    engine = SignalEngine()
    expected = engine.generate(strategy_input, strategy.evaluate(strategy_input)).signal
    assert expected is not None

    (item,) = build_latest_signals(make_results([(result, ())]), strategy, engine).items

    assert item.signal == expected
    assert item.signal.model_dump_json() == expected.model_dump_json()
    assert item.signal.risk_per_unit == Decimal("1.851851835185185184")
