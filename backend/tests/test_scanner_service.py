import asyncio
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import (
    DataQuality,
    DataQualityStatus,
    Instrument,
    InstrumentId,
    MarketType,
    OHLCVCandle,
    ProviderInstrumentMapping,
    TimeFrame,
)
from app.indicators.models import IndicatorSnapshot
from app.indicators.service import IndicatorQuery, compute_indicators
from app.infrastructure.database import Base
from app.infrastructure.persistence import (
    CandleInsertResult,
    CandleRepository,
    InstrumentRepository,
)
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.events import GapReason, IntervalOutcome
from app.market_data.candles.history import CandlePage, CandleQuery, query_candles
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.status import (
    CandleAggregationStatus,
    GapStatus,
    PersistenceStatus,
    SeriesStatus,
    TimeFrameCounters,
    TimeFrameStatus,
)
from app.market_data.candles.writer import CandleWriter
from app.market_data.channels import MarketDataChannel
from app.market_data.events import TradeStreamState
from app.market_data.provider import MarketDataProvider
from app.market_data.service import MarketDataService
from app.market_data.status import (
    ChannelStatus,
    ConnectionState,
    MarketDiagnostics,
    MarketStatus,
    ProviderDiagnostics,
    ProviderStatus,
    SubscriptionState,
)
from app.scanner.assessment import describe_metrics, expected_interval
from app.scanner.models import MetricReason, ScanOutcome, ScanReason, ScanRunOutcome
from app.scanner.runtime import ScannerRuntime
from app.scanner.service import ScannerRunCancelled, ScannerService
from app.scanner.settings import ScannerWatchTarget

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
TARGET_OPEN = T0 + timedelta(minutes=300)
TARGET_CLOSE = TARGET_OPEN + timedelta(minutes=1)
SCAN_AT = TARGET_CLOSE + timedelta(seconds=12)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
SOURCE = "bitvavo"


def instrument(instrument_id: InstrumentId, base: str) -> Instrument:
    return Instrument(
        id=instrument_id,
        symbol=f"{base}-EUR",
        base_asset=base,
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
    )


def candles(
    instrument_id: InstrumentId,
    count: int,
    *,
    volume: Decimal = Decimal("2"),
    timeframe: TimeFrame = TimeFrame.M1,
    last_open_time: datetime = TARGET_OPEN,
) -> list[OHLCVCandle]:
    price = Decimal("100.10") if instrument_id == BTC else Decimal("200.20")
    return [
        OHLCVCandle(
            instrument_id=instrument_id,
            timeframe=timeframe,
            open_time=last_open_time - timeframe.duration * (count - index - 1),
            close_time=last_open_time - timeframe.duration * (count - index - 2),
            open=price,
            high=price + Decimal("1"),
            low=price - Decimal("1"),
            close=price + Decimal("0.5"),
            volume=volume,
            is_final=True,
            source=SOURCE,
        )
        for index in range(count)
    ]


def provider_status(instruments: Sequence[Instrument]) -> ProviderStatus:
    return ProviderStatus(
        source=SOURCE,
        state=ConnectionState.CONNECTED,
        connected_since=T0,
        last_message_at=SCAN_AT,
        last_subscription_at=T0,
        reconnect_count=0,
        last_error=None,
        next_reconnect_at=None,
        markets=tuple(
            MarketStatus(
                external_id=item.symbol,
                instrument_id=item.id,
                subscription=SubscriptionState.SUBSCRIBED,
                order_book=None,
                channels=(
                    ChannelStatus(
                        channel=MarketDataChannel.TRADES,
                        last_event_at=SCAN_AT,
                        last_received_at=SCAN_AT,
                        quality=DataQuality(status=DataQualityStatus.CURRENT),
                    ),
                ),
                diagnostics=MarketDiagnostics(),
            )
            for item in instruments
        ),
        diagnostics=ProviderDiagnostics(),
    )


def aggregation_status(instruments: Sequence[Instrument]) -> CandleAggregationStatus:
    return CandleAggregationStatus(
        timeframes=(TimeFrame.M1,),
        allowed_lateness_seconds=5,
        dropped_input_events=0,
        observation_stalls=0,
        last_observation_stall_at=None,
        series=tuple(
            SeriesStatus(
                instrument_id=item.id,
                source=SOURCE,
                stream_state=TradeStreamState.LIVE,
                coverage_start=T0,
                last_interruption=None,
                trades=0,
                duplicate_trades=0,
                invalid_trades=0,
                timeframes=(
                    TimeFrameStatus(
                        timeframe=TimeFrame.M1,
                        quality=DataQuality(status=DataQualityStatus.CURRENT),
                        next_open_time=TARGET_CLOSE,
                        last_outcome=IntervalOutcome.FINALIZED,
                        last_finalized=None,
                        open_candles=(),
                        recent_gaps=(),
                        counters=TimeFrameCounters(),
                    ),
                ),
            )
            for item in instruments
        ),
        persistence=PersistenceStatus(
            pending=0,
            persisted=0,
            duplicates=0,
            rejected=0,
            dropped=0,
            failed_attempts=0,
            last_error=None,
            last_flush_at=None,
        ),
        pending_input_events=0,
        unhandled_dropped_input_events=0,
    )


def market_data(
    instruments: Sequence[Instrument],
) -> tuple[MarketDataService, MagicMock, MagicMock]:
    provider = MagicMock(spec=MarketDataProvider)
    provider.status.return_value = provider_status(instruments)
    aggregation = MagicMock(spec=CandleAggregationService)
    aggregation.status.return_value = aggregation_status(instruments)
    return MarketDataService(MarketDataEventBus(), [provider], aggregation), provider, aggregation


class FakeRepository:
    def __init__(self, instruments: Sequence[Instrument]) -> None:
        self.instruments = {item.id: item for item in instruments}
        self.mappings = {
            (item.id, SOURCE): ProviderInstrumentMapping(
                instrument_id=item.id, source=SOURCE, external_id=item.symbol
            )
            for item in instruments
        }

    async def get(self, instrument_id: InstrumentId) -> Instrument | None:
        return self.instruments.get(instrument_id)

    async def get_provider_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None:
        return self.mappings.get((instrument_id, source))


class FakeCandles:
    def __init__(self) -> None:
        self.rows: list[OHLCVCandle] = []
        self.queries: list[CandleQuery] = []
        self.errors: dict[InstrumentId, Exception] = {}
        self.blocked: set[InstrumentId] = set()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, session: AsyncSession, query: CandleQuery) -> CandlePage:
        self.queries.append(query)
        if query.instrument_id in self.errors:
            raise self.errors[query.instrument_id]
        if query.instrument_id in self.blocked:
            self.entered.set()
            await self.release.wait()
        rows = sorted(
            (
                candle
                for candle in self.rows
                if candle.instrument_id == query.instrument_id
                and candle.timeframe is query.timeframe
                and candle.source == query.source
                and query.start <= candle.open_time < query.end
            ),
            key=lambda candle: candle.open_time,
        )
        return CandlePage(
            query=query,
            source=query.source,
            candles=tuple(rows[: query.limit]),
            next_from=rows[query.limit].open_time if len(rows) > query.limit else None,
        )


@dataclass
class Harness:
    repository: FakeRepository
    store: FakeCandles
    session: MagicMock
    market_data: MarketDataService
    provider: MagicMock
    aggregation: MagicMock

    def scanner(
        self,
        ids: tuple[InstrumentId, ...] = (BTC,),
        *,
        deadline_seconds: float = 30,
        timeframes: tuple[TimeFrame, ...] = (TimeFrame.M1,),
    ) -> ScannerService:
        factory = cast(async_sessionmaker[AsyncSession], lambda: self.session)
        return ScannerService(
            factory,
            self.market_data,
            tuple(ScannerWatchTarget(instrument_id=item, source=SOURCE) for item in ids),
            timeframes,
            timedelta(seconds=12),
            clock=lambda: SCAN_AT,
            deadline_seconds=deadline_seconds,
        )

    def replace_frame(self, instrument_id: InstrumentId, frame: TimeFrameStatus) -> None:
        status: CandleAggregationStatus = self.aggregation.status.return_value
        self.aggregation.status.return_value = status.model_copy(
            update={
                "series": tuple(
                    item.model_copy(update={"timeframes": (frame,)})
                    if item.instrument_id == instrument_id
                    else item
                    for item in status.series
                )
            }
        )


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    instruments = (instrument(BTC, "BTC"), instrument(ETH, "ETH"))
    repository = FakeRepository(instruments)
    store = FakeCandles()
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.__aexit__.return_value = False
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    session.execute = AsyncMock()
    market, provider, aggregation = market_data(instruments)
    monkeypatch.setattr("app.scanner.service.InstrumentRepository", lambda _: repository)
    monkeypatch.setattr("app.scanner.service.query_candles", store)
    return Harness(repository, store, session, market, provider, aggregation)


@pytest.mark.parametrize(
    ("as_of", "expected_open", "expected_close"),
    [
        (TARGET_CLOSE + timedelta(seconds=11), TARGET_OPEN - timedelta(minutes=1), TARGET_OPEN),
        (TARGET_CLOSE + timedelta(seconds=12), TARGET_OPEN, TARGET_CLOSE),
        (TARGET_CLOSE + timedelta(seconds=72), TARGET_CLOSE, TARGET_CLOSE + timedelta(minutes=1)),
    ],
)
async def test_settlement_boundary_selects_exactly_one_closed_interval(
    as_of: datetime, expected_open: datetime, expected_close: datetime
) -> None:
    assert expected_interval(as_of, TimeFrame.M1, timedelta(seconds=12)) == (
        expected_open,
        expected_close,
    )


async def test_multiple_markets_reuse_indicators_and_do_not_contact_provider(
    harness: Harness,
) -> None:
    harness.store.rows = candles(BTC, 251) + candles(ETH, 251)
    run = await harness.scanner((BTC, ETH)).scan()

    assert run.outcome is ScanRunOutcome.COMPLETED
    assert run.ready_count == run.processed_count == run.expected_count == 2
    assert [result.target.instrument_id for result in run.results] == [BTC, ETH]
    assert all(result.outcome is ScanOutcome.READY for result in run.results)
    assert all(result.input_trace is not None for result in run.results)
    assert all(
        result.input_trace.candle_count == 251
        for result in run.results
        if result.input_trace is not None
    )
    assert all(result.input_trace.sha256 for result in run.results if result.input_trace)
    queries = harness.store.queries[:]
    assert len(queries) == 4
    assert all(query.source == SOURCE for query in queries)
    assert [query.limit for query in queries] == [1, 250, 1, 250]
    assert queries[0].start == TARGET_OPEN and queries[0].end == TARGET_CLOSE
    assert harness.session.execute.await_count == 2
    assert all(
        item.args[0].text == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        for item in harness.session.execute.await_args_list
    )
    expected = await compute_indicators(
        harness.session,
        IndicatorQuery(
            instrument_id=BTC,
            timeframe=TimeFrame.M1,
            start=TARGET_OPEN,
            end=TARGET_CLOSE,
            limit=1,
            source=SOURCE,
        ),
        fetch_page=harness.store,
    )
    assert run.results[0].indicators == expected.snapshots[0]
    assert run.results[0].calculation == expected.metadata
    assert harness.provider.mock_calls == [call.status(), call.status()]


async def test_service_rejects_non_minute_and_duplicate_timeframes(harness: Harness) -> None:
    for timeframes in (
        (),
        (TimeFrame.M5,),
        (TimeFrame.M1, TimeFrame.M5),
        (TimeFrame.M1, TimeFrame.M1),
    ):
        with pytest.raises(ValueError, match="only the 1m timeframe"):
            harness.scanner(timeframes=timeframes)


async def test_same_instrument_is_isolated_across_sources(harness: Harness) -> None:
    other_source = "other-feed"
    harness.repository.mappings[(BTC, other_source)] = ProviderInstrumentMapping(
        instrument_id=BTC, source=other_source, external_id="BTC_EUR"
    )
    bitvavo_candles = candles(BTC, 50)
    other_candles = [
        item.model_copy(
            update={
                "source": other_source,
                "open": Decimal("200"),
                "high": Decimal("201"),
                "low": Decimal("199"),
                "close": Decimal("200.5"),
            }
        )
        for item in bitvavo_candles
    ]
    harness.store.rows = bitvavo_candles + other_candles
    original: ProviderStatus = harness.provider.status.return_value
    other_market = original.markets[0].model_copy(update={"external_id": "BTC_EUR"})
    other_provider = MagicMock(spec=MarketDataProvider)
    other_provider.status.return_value = original.model_copy(
        update={"source": other_source, "markets": (other_market,)}
    )
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    other_series = status.series[0].model_copy(update={"source": other_source})
    harness.aggregation.status.return_value = status.model_copy(
        update={"series": (*status.series, other_series)}
    )
    market = MarketDataService(
        MarketDataEventBus(), [harness.provider, other_provider], harness.aggregation
    )
    scanner = ScannerService(
        cast(async_sessionmaker[AsyncSession], lambda: harness.session),
        market,
        (
            ScannerWatchTarget(instrument_id=BTC, source=SOURCE),
            ScannerWatchTarget(instrument_id=BTC, source=other_source),
        ),
        (TimeFrame.M1,),
        timedelta(seconds=12),
        clock=lambda: SCAN_AT,
    )

    run = await scanner.scan()
    assert [item.outcome for item in run.results] == [ScanOutcome.READY, ScanOutcome.READY]
    assert [item.target.source for item in run.results] == [SOURCE, other_source]
    assert run.results[0].candle is not None and run.results[1].candle is not None
    assert run.results[0].candle.close == Decimal("100.60")
    assert run.results[1].candle.close == Decimal("200.5")
    assert other_provider.mock_calls == [call.status(), call.status()]

    current: CandleAggregationStatus = harness.aggregation.status.return_value
    bitvavo_series = current.series[0]
    changed_frame = bitvavo_series.timeframes[0].model_copy(
        update={
            "counters": TimeFrameCounters(corrections_required=1),
            "latest_correction_open_time": TARGET_OPEN,
        }
    )
    changed_series = bitvavo_series.model_copy(update={"timeframes": (changed_frame,)})
    harness.aggregation.status.return_value = current.model_copy(
        update={"series": (changed_series, *current.series[1:])}
    )
    next_run = await scanner.scan()
    assert [item.outcome for item in next_run.results] == [
        ScanOutcome.UNAVAILABLE,
        ScanOutcome.READY,
    ]


async def test_direct_service_is_limited_to_twenty_results(harness: Harness) -> None:
    targets = tuple(
        ScannerWatchTarget(instrument_id=InstrumentId(UUID(int=index + 1)), source=SOURCE)
        for index in range(20)
    )
    factory = cast(async_sessionmaker[AsyncSession], lambda: harness.session)
    scanner = ScannerService(
        factory,
        harness.market_data,
        targets,
        (TimeFrame.M1,),
        timedelta(seconds=12),
    )
    assert len(scanner.targets) == 20
    with pytest.raises(ValueError, match="at most 20"):
        ScannerService(
            factory,
            harness.market_data,
            (*targets, ScannerWatchTarget(instrument_id=InstrumentId(uuid4()), source=SOURCE)),
            (TimeFrame.M1,),
            timedelta(seconds=12),
        )
    with pytest.raises(ValueError, match="must be unique"):
        ScannerService(
            factory,
            harness.market_data,
            (targets[0], targets[0]),
            (TimeFrame.M1,),
            timedelta(seconds=12),
        )


@pytest.mark.parametrize(
    ("count", "outcome"), [(49, ScanOutcome.WARMING_UP), (50, ScanOutcome.READY)]
)
async def test_indicator_warmup_boundary(
    harness: Harness, count: int, outcome: ScanOutcome
) -> None:
    harness.store.rows = candles(BTC, count)
    (result,) = (await harness.scanner().scan()).results

    assert result.outcome is outcome
    assert result.indicators is not None
    assert result.indicators.bars_in_segment == count
    if outcome is ScanOutcome.WARMING_UP:
        assert ScanReason.WARMING_UP in result.reasons


async def test_gap_resets_warmup_and_is_preserved(harness: Harness) -> None:
    missing = TARGET_OPEN - timedelta(minutes=20)
    harness.store.rows = [candle for candle in candles(BTC, 80) if candle.open_time != missing]
    (result,) = (await harness.scanner().scan()).results

    assert result.outcome is ScanOutcome.WARMING_UP
    assert result.indicators is not None
    assert result.indicators.bars_in_segment == 20
    assert result.indicators.segment_start == missing + timedelta(minutes=1)
    assert len(result.gaps) == 1
    assert result.gaps[0].missing_intervals == 1


async def test_input_fingerprint_tracks_the_actual_candles(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    scanner = harness.scanner()
    (first,) = (await scanner.scan()).results
    (same,) = (await scanner.scan()).results
    assert first.input_trace is not None and same.input_trace is not None
    assert first.input_trace.sha256 == same.input_trace.sha256

    harness.store.rows[0] = harness.store.rows[0].model_copy(update={"close": Decimal("100.61")})
    (changed,) = (await scanner.scan()).results
    assert changed.input_trace is not None
    assert changed.input_trace.sha256 != first.input_trace.sha256


async def test_missing_target_never_falls_back_and_waits_for_persistence(harness: Harness) -> None:
    history = candles(BTC, 51)
    target = history[-1]
    harness.store.rows = history[:-1]
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    frame = status.series[0].timeframes[0].model_copy(update={"last_finalized": target})
    harness.replace_frame(BTC, frame)

    (missing,) = (await harness.scanner().scan()).results
    assert missing.outcome is ScanOutcome.UNAVAILABLE
    assert missing.candle is None and missing.indicators is None
    assert ScanReason.EXPECTED_CANDLE_MISSING in missing.reasons
    assert ScanReason.FINALIZED_NOT_PERSISTED in missing.reasons
    assert len(harness.store.queries) == 1

    harness.store.rows.append(target)
    (persisted,) = (await harness.scanner().scan()).results
    assert persisted.outcome is ScanOutcome.READY
    assert persisted.candle == target


@pytest.mark.parametrize(
    ("gap_reason", "reason"),
    [
        (GapReason.NO_TRADES, ScanReason.NO_TRADES),
        (GapReason.INCOMPLETE, ScanReason.INCOMPLETE_COVERAGE),
    ],
)
async def test_known_missing_interval_reports_its_exact_gap_reason(
    harness: Harness, gap_reason: GapReason, reason: ScanReason
) -> None:
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    gap = GapStatus(
        open_time=TARGET_OPEN,
        close_time=TARGET_CLOSE,
        reason=gap_reason,
        observed_trades=0,
        detail=None,
    )
    frame = status.series[0].timeframes[0].model_copy(update={"recent_gaps": (gap,)})
    harness.replace_frame(BTC, frame)

    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert reason in result.reasons


async def test_persisted_candle_conflicting_with_known_gap_is_not_ready(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    gap = GapStatus(
        open_time=TARGET_OPEN,
        close_time=TARGET_CLOSE,
        reason=GapReason.INCOMPLETE,
        observed_trades=0,
        detail=None,
    )
    frame = status.series[0].timeframes[0].model_copy(update={"recent_gaps": (gap,)})
    harness.replace_frame(BTC, frame)

    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.CANDLE_GAP_CONFLICT in result.reasons


async def test_stale_feed_and_mapping_mismatch_are_not_ready(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    channel = market.channels[0].model_copy(
        update={"quality": DataQuality(status=DataQualityStatus.STALE)}
    )
    stale = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (stale, *provider.markets[1:])}
    )
    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.TRADES_STALE in result.reasons

    missing_timestamp = market.channels[0].model_copy(update={"last_received_at": None})
    incomplete_market = market.model_copy(update={"channels": (missing_timestamp,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (incomplete_market, *provider.markets[1:])}
    )
    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.TRADES_UNAVAILABLE in result.reasons

    mismatched = market.model_copy(update={"instrument_id": ETH})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (mismatched, *provider.markets[1:])}
    )
    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.INVALID
    assert ScanReason.MAPPING_MISMATCH in result.reasons


@pytest.mark.parametrize(
    ("received_at", "reason"),
    [
        (SCAN_AT, None),
        (SCAN_AT - timedelta(seconds=120), None),
        (
            SCAN_AT - timedelta(seconds=120, microseconds=1),
            ScanReason.TRADES_STALE,
        ),
        (SCAN_AT + timedelta(microseconds=1), ScanReason.TRADES_INVALID),
        (None, ScanReason.TRADES_UNAVAILABLE),
        (SCAN_AT.replace(tzinfo=None), ScanReason.TRADES_INVALID),
    ],
)
async def test_receipt_timestamp_is_checked_against_snapshot(
    harness: Harness, received_at: datetime | None, reason: ScanReason | None
) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    channel = market.channels[0].model_copy(update={"last_received_at": received_at})
    changed = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (changed, *provider.markets[1:])}
    )

    (result,) = (await harness.scanner().scan()).results
    if reason is None:
        assert result.outcome is ScanOutcome.READY
    else:
        expected_outcome = (
            ScanOutcome.INVALID if reason is ScanReason.TRADES_INVALID else ScanOutcome.UNAVAILABLE
        )
        assert result.outcome is expected_outcome
        assert reason in result.reasons


async def test_old_receipt_timestamp_does_not_duplicate_stale_reason(
    harness: Harness,
) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    channel = market.channels[0].model_copy(
        update={
            "last_received_at": SCAN_AT - timedelta(seconds=121),
            "quality": DataQuality(status=DataQualityStatus.STALE),
        }
    )
    changed = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (changed, *provider.markets[1:])}
    )

    (result,) = (await harness.scanner().scan()).results
    assert result.reasons.count(ScanReason.TRADES_STALE) == 1


async def test_market_snapshot_captures_time_after_status_reads(harness: Harness) -> None:
    events: list[str] = []
    provider_status_value: ProviderStatus = harness.provider.status.return_value
    aggregation_status_value: CandleAggregationStatus = harness.aggregation.status.return_value

    def read_provider() -> ProviderStatus:
        events.append("provider")
        return provider_status_value

    def read_candles() -> CandleAggregationStatus:
        events.append("candles")
        return aggregation_status_value

    harness.provider.status.side_effect = read_provider
    harness.aggregation.status.side_effect = read_candles
    scanner = harness.scanner()

    def read_clock() -> datetime:
        events.append("clock")
        return SCAN_AT

    scanner._clock = read_clock

    snapshot = scanner.market_snapshot()

    assert events == ["provider", "candles", "clock"]
    assert snapshot.captured_at == SCAN_AT


@pytest.mark.parametrize(
    ("event_at", "reason"),
    [
        (SCAN_AT - timedelta(seconds=120), None),
        (
            SCAN_AT - timedelta(seconds=120, microseconds=1),
            ScanReason.TRADE_TIMESTAMP_TOO_OLD,
        ),
        (SCAN_AT + timedelta(seconds=10), None),
        (
            SCAN_AT + timedelta(seconds=10, microseconds=1),
            ScanReason.TRADE_TIMESTAMP_FROM_FUTURE,
        ),
        (None, ScanReason.TRADE_TIMESTAMP_MISSING),
        (SCAN_AT.replace(tzinfo=None), ScanReason.TRADE_TIMESTAMP_INVALID),
    ],
)
async def test_exchange_timestamp_is_checked_against_snapshot(
    harness: Harness, event_at: datetime | None, reason: ScanReason | None
) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    channel = market.channels[0].model_copy(update={"last_event_at": event_at})
    changed = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (changed, *provider.markets[1:])}
    )

    (result,) = (await harness.scanner().scan()).results
    if reason is None:
        assert result.outcome is ScanOutcome.READY
    else:
        assert result.outcome is ScanOutcome.UNAVAILABLE
        assert reason in result.reasons


async def test_exchange_and_receive_timestamps_are_not_compared(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    channel = market.channels[0].model_copy(
        update={
            "last_event_at": SCAN_AT,
            "last_received_at": SCAN_AT - timedelta(seconds=1),
        }
    )
    changed = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (changed, *provider.markets[1:])}
    )

    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.READY


@pytest.mark.parametrize(
    ("age", "reason"),
    [
        (timedelta(0), None),
        (timedelta(seconds=120), None),
        (timedelta(seconds=120, microseconds=1), ScanReason.CANDLE_TOO_OLD),
        (timedelta(microseconds=-1), ScanReason.CANDLE_FROM_FUTURE),
    ],
)
async def test_scan_checks_candle_age_at_the_final_snapshot(
    harness: Harness, age: timedelta, reason: ScanReason | None
) -> None:
    harness.store.rows = candles(BTC, 50)
    provider: ProviderStatus = harness.provider.status.return_value
    market = provider.markets[0]
    final_at = TARGET_CLOSE + age
    trade_at = min(SCAN_AT, final_at)
    channel = market.channels[0].model_copy(
        update={"last_event_at": trade_at, "last_received_at": trade_at}
    )
    changed = market.model_copy(update={"channels": (channel,)})
    harness.provider.status.return_value = provider.model_copy(
        update={"markets": (changed, *provider.markets[1:])}
    )
    scanner = harness.scanner()
    scanner._clock = MagicMock(side_effect=[SCAN_AT, SCAN_AT, final_at, final_at])

    (result,) = (await scanner.scan()).results
    if reason is None:
        assert result.outcome is ScanOutcome.READY
    else:
        assert result.outcome is ScanOutcome.UNAVAILABLE
        assert reason in result.reasons


async def test_feed_reconnect_during_scan_is_not_ready(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    before: ProviderStatus = harness.provider.status.return_value
    after = before.model_copy(update={"reconnect_count": 1, "connected_since": SCAN_AT})
    harness.provider.status.side_effect = [before, after]

    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.FEED_CHANGED_DURING_SCAN in result.reasons


async def test_missing_mapping_and_database_failure_are_isolated(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50) + candles(ETH, 50)
    del harness.repository.mappings[(BTC, SOURCE)]
    run = await harness.scanner((BTC, ETH)).scan()
    assert run.results[0].outcome is ScanOutcome.INVALID
    assert ScanReason.MAPPING_MISSING in run.results[0].reasons
    assert run.results[1].outcome is ScanOutcome.READY

    btc = harness.repository.instruments[BTC]
    harness.repository.mappings[(BTC, SOURCE)] = ProviderInstrumentMapping(
        instrument_id=BTC, source=SOURCE, external_id=btc.symbol
    )
    harness.store.errors[BTC] = SQLAlchemyError("test database failure")
    run = await harness.scanner((BTC, ETH)).scan()
    assert run.outcome is ScanRunOutcome.PARTIAL
    assert run.results[0].outcome is ScanOutcome.ERROR
    assert ScanReason.DATABASE_ERROR in run.results[0].reasons
    assert run.results[1].outcome is ScanOutcome.READY


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("unknown", ScanReason.INSTRUMENT_UNKNOWN),
        ("inactive", ScanReason.INSTRUMENT_INACTIVE),
        ("unsupported", ScanReason.UNSUPPORTED_MARKET_TYPE),
        ("mismatched_mapping", ScanReason.MAPPING_MISMATCH),
    ],
)
async def test_invalid_instrument_configuration_is_reported(
    harness: Harness, problem: str, reason: ScanReason
) -> None:
    if problem == "unknown":
        del harness.repository.instruments[BTC]
    elif problem == "inactive":
        harness.repository.instruments[BTC] = harness.repository.instruments[BTC].model_copy(
            update={"is_active": False}
        )
    elif problem == "unsupported":
        harness.repository.instruments[BTC] = harness.repository.instruments[BTC].model_copy(
            update={"market_type": MarketType.STOCK}
        )
    else:
        harness.repository.mappings[(BTC, SOURCE)] = ProviderInstrumentMapping(
            instrument_id=ETH, source=SOURCE, external_id="BTC-EUR"
        )

    (result,) = (await harness.scanner().scan()).results
    assert result.outcome is ScanOutcome.INVALID
    assert reason in result.reasons
    assert harness.store.queries == []


async def test_invalid_candle_and_zero_volume_are_explicit(harness: Harness) -> None:
    history = candles(BTC, 50, volume=Decimal(0))
    harness.store.rows = history
    (ready,) = (await harness.scanner().scan()).results
    assert ready.outcome is ScanOutcome.READY
    assert ready.metrics is not None
    assert ready.metrics.relative_volume.value is None
    assert ready.metrics.relative_volume.reason is MetricReason.ZERO_VOLUME_AVERAGE

    harness.store.rows[-1] = history[-1].model_copy(update={"is_final": False})
    (invalid,) = (await harness.scanner().scan()).results
    assert invalid.outcome is ScanOutcome.INVALID
    assert ScanReason.INVALID_CANDLE_DATA in invalid.reasons


async def test_descriptive_metrics_use_decimal_and_explain_missing_inputs() -> None:
    candle = OHLCVCandle(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        open_time=TARGET_OPEN,
        close_time=TARGET_CLOSE,
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("100"),
        close=Decimal("110"),
        volume=Decimal("2"),
        is_final=True,
        source=SOURCE,
    )
    indicator = IndicatorSnapshot(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        source=SOURCE,
        open_time=TARGET_OPEN,
        close_time=TARGET_CLOSE,
        segment_start=TARGET_OPEN - timedelta(minutes=19),
        bars_in_segment=20,
        gap_before=False,
        atr_14=Decimal("5.5"),
        volume_sma_20=Decimal("4"),
    )
    metrics = describe_metrics(candle, indicator)
    assert metrics.candle_return_percent.value == Decimal("10")
    assert metrics.atr_percent.value == Decimal("5")
    assert metrics.relative_volume.value == Decimal("0.5")

    incomplete = indicator.model_copy(update={"atr_14": None, "volume_sma_20": None})
    missing = describe_metrics(candle, incomplete)
    assert missing.atr_percent.reason is MetricReason.INSUFFICIENT_HISTORY
    assert missing.relative_volume.reason is MetricReason.INSUFFICIENT_HISTORY


@pytest.mark.parametrize(
    ("reason", "counter_field", "time_field"),
    [
        (
            ScanReason.CORRECTIONS_OBSERVED,
            "corrections_required",
            "latest_correction_open_time",
        ),
        (
            ScanReason.UNVERIFIABLE_LATE_TRADES,
            "unverifiable_late_trades",
            "latest_unverifiable_late_open_time",
        ),
    ],
)
@pytest.mark.parametrize(
    ("minutes_before", "blocked"), [(-1, True), (0, True), (250, True), (251, False)]
)
async def test_integrity_watermark_covers_the_full_indicator_input(
    harness: Harness,
    reason: ScanReason,
    counter_field: str,
    time_field: str,
    minutes_before: int,
    blocked: bool,
) -> None:
    harness.store.rows = candles(BTC, 251)
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    counters = TimeFrameCounters().model_copy(update={counter_field: 1})
    frame = (
        status.series[0]
        .timeframes[0]
        .model_copy(
            update={
                "counters": counters,
                time_field: TARGET_OPEN - timedelta(minutes=minutes_before),
            }
        )
    )
    harness.replace_frame(BTC, frame)
    scanner = harness.scanner()

    for _ in range(2):
        (result,) = (await scanner.scan()).results
        assert reason in result.warnings
        assert (reason in result.reasons) is blocked
        assert result.outcome is (ScanOutcome.UNAVAILABLE if blocked else ScanOutcome.READY)


async def test_correction_during_scan_blocks_only_its_market(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50) + candles(ETH, 50)
    harness.store.blocked.add(BTC)
    scanner = harness.scanner((BTC, ETH))
    task = asyncio.create_task(scanner.scan())
    try:
        await asyncio.wait_for(harness.store.entered.wait(), timeout=5)
        status: CandleAggregationStatus = harness.aggregation.status.return_value
        frame = (
            status.series[0]
            .timeframes[0]
            .model_copy(
                update={
                    "counters": TimeFrameCounters(corrections_required=1),
                    "latest_correction_open_time": TARGET_OPEN - timedelta(minutes=250),
                }
            )
        )
        harness.replace_frame(BTC, frame)
        harness.store.release.set()
        run = await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    assert run.results[0].outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.CORRECTIONS_OBSERVED in run.results[0].reasons
    assert run.results[1].outcome is ScanOutcome.READY


async def test_counter_regression_during_scan_blocks_even_old_corrections(
    harness: Harness,
) -> None:
    harness.store.rows = candles(BTC, 50)
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    original = status.series[0].timeframes[0]
    changed = original.model_copy(
        update={
            "counters": TimeFrameCounters(corrections_required=1),
            "latest_correction_open_time": TARGET_OPEN - timedelta(minutes=251),
        }
    )
    harness.replace_frame(BTC, changed)
    harness.store.blocked.add(BTC)
    task = asyncio.create_task(harness.scanner().scan())
    try:
        await asyncio.wait_for(harness.store.entered.wait(), timeout=5)
        harness.replace_frame(BTC, original)
        harness.store.release.set()
        run = await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    (result,) = run.results
    assert result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.CANDLE_INTEGRITY_COUNTER_REGRESSED in result.reasons


@pytest.mark.parametrize(
    ("reason", "counter_field", "time_field"),
    [
        (
            ScanReason.CORRECTIONS_OBSERVED,
            "corrections_required",
            "latest_correction_open_time",
        ),
        (
            ScanReason.UNVERIFIABLE_LATE_TRADES,
            "unverifiable_late_trades",
            "latest_unverifiable_late_open_time",
        ),
    ],
)
async def test_correction_after_scan_invalidates_read_without_changing_history(
    harness: Harness, reason: ScanReason, counter_field: str, time_field: str
) -> None:
    harness.store.rows = candles(BTC, 50) + candles(ETH, 50)
    scanner = harness.scanner((BTC, ETH))
    run = await scanner.scan()
    runtime = ScannerRuntime(True, scanner)
    runtime._record(run)
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    frame = (
        status.series[0]
        .timeframes[0]
        .model_copy(
            update={
                "counters": TimeFrameCounters().model_copy(update={counter_field: 1}),
                time_field: TARGET_OPEN - timedelta(minutes=250),
            }
        )
    )
    harness.replace_frame(BTC, frame)

    current = runtime.results()
    assert current is not None
    assert current.run == run
    assert run.results[0].outcome is ScanOutcome.READY
    assert reason in current.validity[0].reasons
    assert current.current_ready_targets == (run.results[1].target,)

    next_run = await scanner.scan()
    assert next_run.results[0].outcome is ScanOutcome.UNAVAILABLE
    assert next_run.results[1].outcome is ScanOutcome.READY


async def test_unknown_and_regressed_counters_fail_closed_across_scans(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    scanner = harness.scanner()
    runtime = ScannerRuntime(True, scanner)
    runtime._record(await scanner.scan())
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    original = status.series[0].timeframes[0]

    missing_time = original.model_copy(
        update={"counters": TimeFrameCounters(corrections_required=1)}
    )
    harness.replace_frame(BTC, missing_time)
    unknown = runtime.results()
    assert unknown is not None
    assert ScanReason.CANDLE_INTEGRITY_UNKNOWN in unknown.validity[0].reasons

    known = missing_time.model_copy(update={"latest_correction_open_time": TARGET_OPEN})
    harness.replace_frame(BTC, known)
    corrected = runtime.results()
    assert corrected is not None
    assert ScanReason.CORRECTIONS_OBSERVED in corrected.validity[0].reasons

    unknown_count = original.model_copy(
        update={"counters": TimeFrameCounters().model_copy(update={"corrections_required": None})}
    )
    harness.replace_frame(BTC, unknown_count)
    unknown = runtime.results()
    assert unknown is not None
    assert ScanReason.CANDLE_INTEGRITY_UNKNOWN in unknown.validity[0].reasons

    harness.replace_frame(BTC, original.model_copy(update={"counters": None}))
    unknown = runtime.results()
    assert unknown is not None
    assert ScanReason.CANDLE_INTEGRITY_UNKNOWN in unknown.validity[0].reasons

    harness.replace_frame(BTC, original)
    regressed = runtime.results()
    assert regressed is not None
    assert ScanReason.CANDLE_INTEGRITY_COUNTER_REGRESSED in regressed.validity[0].reasons
    (next_result,) = (await scanner.scan()).results
    assert next_result.outcome is ScanOutcome.UNAVAILABLE
    assert ScanReason.CANDLE_INTEGRITY_COUNTER_REGRESSED in next_result.reasons


async def test_unknown_marker_does_not_hide_a_later_counter_regression(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50)
    scanner = harness.scanner()
    runtime = ScannerRuntime(True, scanner)
    runtime._record(await scanner.scan())
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    original = status.series[0].timeframes[0]
    harness.replace_frame(
        BTC, original.model_copy(update={"counters": TimeFrameCounters(corrections_required=1)})
    )
    unknown = runtime.results()
    assert unknown is not None
    assert ScanReason.CANDLE_INTEGRITY_UNKNOWN in unknown.validity[0].reasons

    harness.replace_frame(BTC, original)
    regressed = runtime.results()
    assert regressed is not None
    assert ScanReason.CANDLE_INTEGRITY_COUNTER_REGRESSED in regressed.validity[0].reasons
    (result,) = (await scanner.scan()).results
    assert result.outcome is ScanOutcome.UNAVAILABLE


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"pending_input_events": 1}, ScanReason.AGGREGATION_INPUT_PENDING),
        ({"unhandled_dropped_input_events": 1}, ScanReason.AGGREGATION_INPUT_DROPPED),
        ({"pending_input_events": None}, ScanReason.AGGREGATION_INPUT_UNKNOWN),
    ],
)
async def test_pending_input_blocks_all_markets_until_handled(
    harness: Harness, change: dict[str, int | None], reason: ScanReason
) -> None:
    harness.store.rows = candles(BTC, 50) + candles(ETH, 50)
    scanner = harness.scanner((BTC, ETH))
    runtime = ScannerRuntime(True, scanner)
    run = await scanner.scan()
    runtime._record(run)
    status: CandleAggregationStatus = harness.aggregation.status.return_value
    harness.aggregation.status.return_value = status.model_copy(update=change)

    current = runtime.results()
    assert current is not None and current.run == run
    assert current.current_ready_targets == ()
    assert all(reason in validity.reasons for validity in current.validity)
    during = await scanner.scan()
    assert all(result.outcome is ScanOutcome.UNAVAILABLE for result in during.results)
    assert all(reason in result.reasons for result in during.results)

    harness.aggregation.status.return_value = status
    after = await scanner.scan()
    assert after.ready_count == 2


async def test_deadline_and_cancellation_publish_unfinished_targets(harness: Harness) -> None:
    harness.store.rows = candles(BTC, 50) + candles(ETH, 50)
    harness.store.blocked.add(ETH)
    run = await harness.scanner((BTC, ETH), deadline_seconds=0.25).scan()
    assert run.outcome is ScanRunOutcome.PARTIAL
    assert run.processed_count == 1
    assert ScanReason.DEADLINE_EXCEEDED in run.reasons
    assert ScanReason.DEADLINE_EXCEEDED in run.results[1].reasons

    harness.store.entered.clear()
    task = asyncio.create_task(harness.scanner((BTC, ETH)).scan())
    try:
        await asyncio.wait_for(harness.store.entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(ScannerRunCancelled) as cancelled:
            await task
        assert cancelled.value.run.outcome is ScanRunOutcome.CANCELLED
        assert ScanReason.SCAN_CANCELLED in cancelled.value.run.results[1].reasons
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def test_deadline_is_reported_even_if_synchronous_work_blocks_the_loop(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.store.rows = candles(BTC, 50)
    monotonic = MagicMock(side_effect=[0.0, 31.0, 31.0])
    monkeypatch.setattr("app.scanner.service.perf_counter", monotonic)
    run = await harness.scanner().scan()

    assert run.outcome is ScanRunOutcome.PARTIAL
    assert run.processed_count == 1
    assert ScanReason.DEADLINE_EXCEEDED in run.reasons


async def test_maximum_scan_load_yields_without_candle_observation_stalls(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    instruments = tuple(
        instrument(InstrumentId(UUID(int=index + 1)), f"A{index}") for index in range(20)
    )
    repository = FakeRepository(instruments)
    monkeypatch.setattr("app.scanner.service.InstrumentRepository", lambda _: repository)
    market, _, _ = market_data(instruments)
    for item in instruments:
        harness.store.rows.extend(candles(item.id, 251))
    scanner = ScannerService(
        cast(async_sessionmaker[AsyncSession], lambda: harness.session),
        market,
        tuple(ScannerWatchTarget(instrument_id=item.id, source=SOURCE) for item in instruments),
        (TimeFrame.M1,),
        timedelta(seconds=12),
        clock=lambda: SCAN_AT,
    )

    async def unused_store(candles_to_store: Sequence[OHLCVCandle]) -> CandleInsertResult:
        raise AssertionError("The scanner must not persist candles")

    heartbeat = CandleAggregationService(
        MarketDataEventBus(),
        CandleAggregator((TimeFrame.M1, TimeFrame.M5), timedelta(seconds=5)),
        CandleWriter(unused_store, batch_size=100, flush_interval=timedelta(seconds=5)),
    )
    delays: list[float] = []
    finished = asyncio.Event()

    async def monitor_loop() -> None:
        previous = perf_counter()
        while not finished.is_set():
            await asyncio.sleep(0)
            now = perf_counter()
            delays.append(now - previous)
            previous = now

    await heartbeat.start()
    monitor = asyncio.create_task(monitor_loop())
    await asyncio.sleep(0)
    try:
        run = await scanner.scan()
    finally:
        finished.set()
        await monitor
        await heartbeat.stop()

    assert run.outcome is ScanRunOutcome.COMPLETED
    assert run.expected_count == run.processed_count == run.ready_count == 20
    for result in run.results:
        assert result.input_trace is not None
        assert result.input_trace.candle_count == 251
    assert max(delays) <= 0.5
    assert heartbeat.status().observation_stalls == 0


@pytest_asyncio.fixture
async def scanner_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_postgres_scan_uses_one_read_only_repeatable_snapshot(
    scanner_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    btc = instrument(BTC, "BTC")
    history = candles(BTC, 51)
    missing = history[-2]
    async with scanner_sessions() as session, session.begin():
        repository = InstrumentRepository(session)
        await repository.add(btc)
        await repository.add_provider_mapping(
            ProviderInstrumentMapping(instrument_id=BTC, source=SOURCE, external_id=btc.symbol)
        )
        await CandleRepository(session).add_finalized([item for item in history if item != missing])

    inserted = False

    async def concurrent_fetch(session: AsyncSession, query: CandleQuery) -> CandlePage:
        nonlocal inserted
        page = await query_candles(session, query)
        if not inserted:
            assert await session.scalar(text("SHOW transaction_read_only")) == "on"
            assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            async with scanner_sessions() as writer, writer.begin():
                await CandleRepository(writer).add_finalized([missing])
            inserted = True
        return page

    monkeypatch.setattr("app.scanner.service.query_candles", concurrent_fetch)
    market, _, _ = market_data((btc,))
    scanner = ScannerService(
        scanner_sessions,
        market,
        (ScannerWatchTarget(instrument_id=BTC, source=SOURCE),),
        (TimeFrame.M1,),
        timedelta(seconds=12),
        clock=lambda: SCAN_AT,
    )
    (first,) = (await scanner.scan()).results
    assert first.outcome is ScanOutcome.WARMING_UP
    assert first.indicators is not None and first.indicators.bars_in_segment == 1
    assert first.gaps[0].missing_intervals == 1

    (second,) = (await scanner.scan()).results
    assert second.outcome is ScanOutcome.READY
    async with scanner_sessions() as session:
        count: int = (
            await session.execute(text("SELECT count(*) FROM ohlcv_candles"))
        ).scalar_one()
    assert count == len(history)
