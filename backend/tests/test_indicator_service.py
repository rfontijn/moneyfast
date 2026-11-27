"""Read-only indicator service tests.

Most tests use an in-memory stand-in for ``query_candles``; one test uses PostgreSQL and
needs TEST_DATABASE_URL (postgresql+asyncpg://...).

Cross-request comparisons use the MVP acceptance thresholds. ``R`` is the price range
``max(high) - min(low)`` of the candles passed to ``tolerances()``; the tests pass the full
calculation history of both runs (earliest ``calculation_start`` to the end of the range):

- EMA, MACD and ATR: ``max(1e-4 * R, 1e-24 * max(close))``; the second term is the fallback
  for zero or near-zero ranges.
- RSI: 0.001 points.
- Bollinger Bands and Volume SMA: exact (window indicators do not depend on history).
- Identical segment start on both sides: every value exact.

These thresholds are empirical acceptance criteria for the default settings, not
mathematically guaranteed maximum deviations; the adversarial tests show where they fail.
"""

import os
import random
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import Instrument, InstrumentId, MarketType, OHLCVCandle, TimeFrame
from app.indicators import (
    DEFAULT_INDICATOR_SETTINGS,
    INDICATOR_FIELDS,
    IndicatorSettings,
    IndicatorSnapshot,
    compute_snapshots,
)
from app.indicators.service import IndicatorQuery, IndicatorSeries, compute_indicators
from app.infrastructure.database import Base
from app.infrastructure.persistence import CandleRepository, InstrumentRepository
from app.market_data.candles.history import (
    AmbiguousCandleSourceError,
    CandlePage,
    CandleQuery,
    CandleQueryError,
    UnknownInstrumentError,
)

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
UNKNOWN = InstrumentId(UUID("00000000-0000-4000-8000-0000000000ff"))
SOURCE = "test-source"
RECURSIVE = frozenset(
    {"ema_9", "ema_20", "ema_50", "macd_line", "macd_signal", "macd_histogram", "atr_14"}
)
EXACT = frozenset({"bollinger_upper", "bollinger_middle", "bollinger_lower", "volume_sma_20"})


def walk(
    count: int,
    *,
    seed: int = 5,
    timeframe: TimeFrame = TimeFrame.M1,
    skip: range = range(0),
    source: str = SOURCE,
) -> list[OHLCVCandle]:
    """Deterministic random walk around 30000 with one candle per interval except ``skip``."""
    rng = random.Random(seed)
    price = Decimal("30000")
    candles: list[OHLCVCandle] = []
    for index in range(count):
        open_price = price
        close = open_price + Decimal(rng.randint(-500_000, 500_000)) / 10**4
        high = max(open_price, close) + Decimal(rng.randint(0, 200_000)) / 10**6
        low = min(open_price, close) - Decimal(rng.randint(0, 200_000)) / 10**6
        price = close
        if index in skip:
            continue
        open_time = T0 + timeframe.duration * index
        candles.append(
            OHLCVCandle(
                instrument_id=BTC,
                timeframe=timeframe,
                open_time=open_time,
                close_time=open_time + timeframe.duration,
                open=open_price,
                high=high,
                low=low,
                close=close,
                volume=Decimal(rng.randint(0, 10**12)) / 10**8,
                is_final=True,
                source=source,
            )
        )
    return candles


def flat(count: int) -> list[OHLCVCandle]:
    price = Decimal("100")
    return [
        OHLCVCandle(
            instrument_id=BTC,
            timeframe=TimeFrame.M1,
            open_time=T0 + timedelta(minutes=index),
            close_time=T0 + timedelta(minutes=index + 1),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=Decimal(1),
            is_final=True,
            source=SOURCE,
        )
        for index in range(count)
    ]


def regime_change(count: int) -> list[OHLCVCandle]:
    """Adversarial history: flat at 110 before minute 150, then alternating 100 / 100.01.

    A run with an early start carries the 110 regime in its slow EMA; a run that starts at
    minute 150 never sees it. The later candles have a range of only 0.01.
    """
    candles: list[OHLCVCandle] = []
    previous = Decimal("110")
    for index in range(count):
        if index < 150:
            open_price = close = Decimal("110")
        else:
            open_price = Decimal("100") if index == 150 else previous
            close = Decimal("100") if index % 2 == 0 else Decimal("100.01")
        previous = close
        candles.append(
            OHLCVCandle(
                instrument_id=BTC,
                timeframe=TimeFrame.M1,
                open_time=minute(index),
                close_time=minute(index + 1),
                open=open_price,
                high=max(open_price, close),
                low=min(open_price, close),
                close=close,
                volume=Decimal(1),
                is_final=True,
                source=SOURCE,
            )
        )
    return candles


class FakeCandleStore:
    """In-memory ``query_candles`` with the same filtering, source and paging rules."""

    def __init__(self, candles: Sequence[OHLCVCandle]) -> None:
        self.candles = sorted(candles, key=lambda candle: candle.open_time)
        self.queries: list[CandleQuery] = []

    async def __call__(self, session: AsyncSession, query: CandleQuery) -> CandlePage:
        self.queries.append(query)
        if query.instrument_id != BTC:
            raise UnknownInstrumentError(query.instrument_id)
        matching = [
            candle
            for candle in self.candles
            if candle.instrument_id == query.instrument_id
            and candle.timeframe is query.timeframe
            and query.start <= candle.open_time < query.end
        ]
        source = query.source
        if source is None:
            sources = sorted({candle.source for candle in matching})
            if len(sources) > 1:
                raise AmbiguousCandleSourceError(tuple(sources))
            if not sources:
                return CandlePage(query=query, source=None, candles=(), next_from=None)
            source = sources[0]
        rows = [candle for candle in matching if candle.source == source]
        next_from = rows[query.limit].open_time if len(rows) > query.limit else None
        return CandlePage(
            query=query, source=source, candles=tuple(rows[: query.limit]), next_from=next_from
        )


def unused_session() -> MagicMock:
    return MagicMock(spec=AsyncSession)


def minute(index: int) -> datetime:
    return T0 + timedelta(minutes=index)


def indicator_query(start_minute: int, end_minute: int, **overrides: Any) -> IndicatorQuery:
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": TimeFrame.M1,
        "start": minute(start_minute),
        "end": minute(end_minute),
    }
    return IndicatorQuery(**(values | overrides))


async def run(
    store: FakeCandleStore,
    query: IndicatorQuery,
    settings: IndicatorSettings = DEFAULT_INDICATOR_SETTINGS,
) -> IndicatorSeries:
    return await compute_indicators(unused_session(), query, settings=settings, fetch_page=store)


# --- Comparison report ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Deviation:
    indicator: str
    open_time: datetime
    absolute: Decimal
    relative: Decimal | None


@dataclass(frozen=True, slots=True)
class ComparisonReport:
    compared_candles: int
    max_absolute: dict[str, Decimal]
    # ``None`` when every reference value of the indicator is zero.
    max_relative: dict[str, Decimal | None]
    largest_absolute: Deviation
    largest_relative: Deviation | None
    deviations: tuple[Deviation, ...]

    def worst(self, indicator: str) -> Deviation | None:
        """Largest absolute deviation of one indicator, with its candle."""
        return max(
            (d for d in self.deviations if d.indicator == indicator),
            key=lambda d: d.absolute,
            default=None,
        )

    def describe(self) -> str:
        lines = [f"compared candles: {self.compared_candles}"]
        for name in INDICATOR_FIELDS:
            worst = self.worst(name)
            at = worst.open_time.isoformat() if worst is not None else "-"
            lines.append(
                f"  {name}: max abs {self.max_absolute[name]:.3E} at {at}, "
                f"max rel {self.max_relative[name]}"
            )
        lines.append(f"largest absolute: {format_deviation(self.largest_absolute)}")
        largest_relative = self.largest_relative
        lines.append(
            "largest relative: "
            + (format_deviation(largest_relative) if largest_relative is not None else "-")
        )
        return "\n".join(lines)


def format_deviation(deviation: Deviation) -> str:
    relative = f"{deviation.relative:.3E}" if deviation.relative is not None else "n/a"
    return (
        f"{deviation.indicator} at {deviation.open_time.isoformat()}: "
        f"abs {deviation.absolute:.3E}, rel {relative}"
    )


def compare(
    candidate: Sequence[IndicatorSnapshot], reference: Sequence[IndicatorSnapshot]
) -> ComparisonReport:
    """Compare snapshots for the same candles; relative = |diff| / |reference|."""
    by_time = {snapshot.open_time: snapshot for snapshot in reference}
    pairs = [(item, by_time[item.open_time]) for item in candidate if item.open_time in by_time]
    assert pairs, "no common candles"
    deviations: list[Deviation] = []
    for item, ref in pairs:
        for name in INDICATOR_FIELDS:
            value, expected = getattr(item, name), getattr(ref, name)
            assert (value is None) == (expected is None), (name, item.open_time)
            if value is None:
                continue
            absolute = abs(value - expected)
            relative = absolute / abs(expected) if expected != 0 else None
            deviations.append(Deviation(name, item.open_time, absolute, relative))
    max_absolute = {
        name: max((d.absolute for d in deviations if d.indicator == name), default=Decimal(0))
        for name in INDICATOR_FIELDS
    }
    max_relative: dict[str, Decimal | None] = {}
    for name in INDICATOR_FIELDS:
        relatives = [
            relative
            for relative in (d.relative for d in deviations if d.indicator == name)
            if relative is not None
        ]
        max_relative[name] = max(relatives, default=None)
    with_relative = [d for d in deviations if d.relative is not None]
    return ComparisonReport(
        compared_candles=len(pairs),
        max_absolute=max_absolute,
        max_relative=max_relative,
        largest_absolute=max(deviations, key=lambda d: d.absolute),
        largest_relative=max(with_relative, key=lambda d: d.relative or Decimal(0), default=None),
        deviations=tuple(deviations),
    )


def tolerances(candles: Sequence[OHLCVCandle]) -> dict[str, Decimal]:
    price_range = max(c.high for c in candles) - min(c.low for c in candles)
    recursive = max(Decimal("1e-4") * price_range, Decimal("1e-24") * max(c.close for c in candles))
    limits = {name: recursive for name in RECURSIVE}
    limits["rsi_14"] = Decimal("0.001")
    limits.update({name: Decimal(0) for name in EXACT})
    return limits


def assert_within_tolerance(report: ComparisonReport, candles: Sequence[OHLCVCandle]) -> None:
    limits = tolerances(candles)
    exceeded = {
        name: (report.max_absolute[name], limits[name])
        for name in INDICATOR_FIELDS
        if report.max_absolute[name] > limits[name]
    }
    assert not exceeded, f"{exceeded}\n{report.describe()}"


# --- Service behaviour ----------------------------------------------------------------------


async def test_warm_up_history_precedes_the_requested_range() -> None:
    candles = walk(700)
    store = FakeCandleStore(candles)

    series = await run(store, indicator_query(400, 500))

    main, warmup = store.queries
    assert (main.start, main.end, main.source) == (minute(400), minute(500), None)
    assert (warmup.start, warmup.end, warmup.limit) == (minute(150), minute(400), 250)
    assert warmup.source == SOURCE
    assert [s.open_time for s in series.snapshots] == [minute(i) for i in range(400, 500)]
    expected = compute_snapshots(candles[150:500]).snapshots[250:]
    assert series.snapshots == expected
    assert series.source == SOURCE
    assert series.next_from is None
    assert series.gaps == ()


async def test_metadata_traces_the_effective_history() -> None:
    store = FakeCandleStore(walk(700))

    series = await run(store, indicator_query(400, 500))

    metadata = series.metadata
    assert metadata.warmup_intervals == 250
    assert metadata.requested_warmup_start == minute(150)
    assert metadata.calculation_start == minute(150)
    assert metadata.warmup_candle_count == 250
    assert metadata.settings == DEFAULT_INDICATOR_SETTINGS
    assert {s.segment_start for s in series.snapshots} == {minute(150)}
    assert [s.bars_in_segment for s in series.snapshots] == list(range(251, 351))


async def test_insufficient_history_returns_partial_snapshots() -> None:
    store = FakeCandleStore(walk(30))

    series = await run(store, indicator_query(0, 60))

    assert series.metadata.calculation_start == minute(0)
    assert series.metadata.warmup_candle_count == 0
    assert series.metadata.requested_warmup_start == minute(-250)
    assert len(series.snapshots) == 30
    assert series.snapshots[0].ema_9 is None
    assert series.snapshots[-1].ema_20 is not None
    assert series.snapshots[-1].ema_50 is None
    assert not any(s.is_complete for s in series.snapshots)


async def test_partial_warm_up_history_is_counted() -> None:
    store = FakeCandleStore(walk(200))

    series = await run(store, indicator_query(100, 200))

    assert series.metadata.calculation_start == minute(0)
    assert series.metadata.warmup_candle_count == 100
    assert series.snapshots == compute_snapshots(store.candles).snapshots[100:]


async def test_empty_range_returns_empty_series_without_warm_up_query() -> None:
    store = FakeCandleStore(walk(100))

    series = await run(store, indicator_query(500, 600))

    assert (series.snapshots, series.gaps, series.source, series.next_from) == ((), (), None, None)
    assert series.metadata.calculation_start is None
    assert series.metadata.warmup_candle_count == 0
    assert len(store.queries) == 1


async def test_5m_candles_use_5m_warm_up_intervals() -> None:
    candles = walk(400, timeframe=TimeFrame.M5)
    store = FakeCandleStore(candles)
    # 5m candles 300..399.
    query = indicator_query(1500, 2000, timeframe=TimeFrame.M5)

    series = await run(store, query)

    assert store.queries[1].start == minute(1500 - 250 * 5)
    assert series.metadata.warmup_candle_count == 250
    assert len(series.snapshots) == 100
    assert series.snapshots == compute_snapshots(candles[50:400]).snapshots[250:]
    assert all(s.timeframe is TimeFrame.M5 for s in series.snapshots)


async def test_limit_and_next_from_are_passed_through() -> None:
    store = FakeCandleStore(walk(700))

    series = await run(store, indicator_query(400, 600, limit=50))

    assert len(series.snapshots) == 50
    assert series.next_from == minute(450)


async def test_session_is_not_used_by_the_service_itself() -> None:
    session = unused_session()
    store = FakeCandleStore(walk(400))

    await compute_indicators(session, indicator_query(300, 400), fetch_page=store)

    assert session.mock_calls == []


async def test_warm_up_can_be_disabled() -> None:
    candles = walk(400)
    store = FakeCandleStore(candles)
    settings = IndicatorSettings(warmup_intervals=0)

    series = await run(store, indicator_query(300, 400), settings)

    assert len(store.queries) == 1
    assert series.metadata.calculation_start == minute(300)
    assert series.snapshots == compute_snapshots(candles[300:]).snapshots


async def test_warm_up_larger_than_one_query_is_rejected() -> None:
    with pytest.raises(ValueError, match="warmup_intervals"):
        await run(
            FakeCandleStore(()), indicator_query(0, 10), IndicatorSettings(warmup_intervals=1001)
        )


async def test_query_errors_propagate() -> None:
    store = FakeCandleStore([*walk(100), *walk(100, seed=9, source="other-source", skip=range(50))])

    with pytest.raises(UnknownInstrumentError):
        await run(store, indicator_query(0, 10, instrument_id=UNKNOWN))
    with pytest.raises(AmbiguousCandleSourceError):
        await run(store, indicator_query(60, 70))
    series = await run(store, indicator_query(60, 70, source="other-source"))
    assert {q.source for q in store.queries[-2:]} == {"other-source"}
    assert series.source == "other-source"


@pytest.mark.parametrize(
    "overrides",
    [
        {"end": minute(0)},
        {"start": datetime(2026, 1, 5, 10, 0)},
        {"limit": 0},
        {"limit": 1001},
        {"end": minute(10_081)},
    ],
)
async def test_invalid_queries_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(CandleQueryError):
        indicator_query(0, 10, **overrides)


async def test_query_timestamps_are_normalized_to_utc() -> None:
    plus_two = datetime(2026, 1, 5, 12, 0, tzinfo=timezone(timedelta(hours=2)))

    query = indicator_query(0, 10, start=plus_two)

    assert query.start == T0
    assert query.start.utcoffset() == timedelta(0)


# --- Request start positions, pagination and tolerance ---------------------------------------


async def test_same_candle_from_different_start_positions_is_within_tolerance() -> None:
    candles = walk(800)
    store = FakeCandleStore(candles)

    early = await run(store, indicator_query(300, 600))
    late = await run(store, indicator_query(400, 600))

    report = compare(late.snapshots, early.snapshots)
    assert report.compared_candles == 200
    assert_within_tolerance(report, candles[50:600])
    # Bounded warm-up: recursive values are close but not identical.
    assert report.max_absolute["ema_50"] > 0, report.describe()
    assert report.largest_absolute.indicator == "ema_50", report.describe()
    assert report.largest_absolute.open_time == minute(400), report.describe()
    assert report.largest_relative is not None
    assert late.metadata.calculation_start == minute(150)
    assert early.metadata.calculation_start == minute(50)


async def test_adjacent_pages_are_contiguous_and_within_tolerance() -> None:
    candles = walk(800)
    store = FakeCandleStore(candles)
    whole = await run(store, indicator_query(300, 500, limit=200))

    first = await run(store, indicator_query(300, 500, limit=100))
    assert first.next_from is not None
    second = await run(
        store, IndicatorQuery(BTC, TimeFrame.M1, first.next_from, minute(500), limit=100)
    )

    pages = [*first.snapshots, *second.snapshots]
    assert [s.open_time for s in pages] == [s.open_time for s in whole.snapshots]
    assert first.snapshots == whole.snapshots[:100]
    assert second.metadata.calculation_start == minute(150)
    report = compare(second.snapshots, whole.snapshots)
    assert_within_tolerance(report, candles[50:500])
    assert report.max_absolute["ema_50"] > 0, report.describe()


async def test_gap_inside_the_warm_up_window_gives_identical_results() -> None:
    candles = walk(800, skip=range(350, 360))
    store = FakeCandleStore(candles)

    early = await run(store, indicator_query(400, 600))
    late = await run(store, indicator_query(450, 600))

    for series in (early, late):
        assert [(g.next_open_time, g.missing_intervals) for g in series.gaps] == [(minute(360), 10)]
        assert {s.segment_start for s in series.snapshots} == {minute(360)}
        assert not any(s.gap_before for s in series.snapshots)
        assert series.metadata.warmup_candle_count == 240
    assert early.metadata.calculation_start == minute(150)
    assert late.metadata.calculation_start == minute(200)
    assert late.snapshots == early.snapshots[50:]
    report = compare(late.snapshots, early.snapshots)
    assert all(value == 0 for value in report.max_absolute.values()), report.describe()


async def test_gap_inside_the_requested_range_is_reported() -> None:
    store = FakeCandleStore(walk(700, skip=range(450, 455)))

    series = await run(store, indicator_query(400, 500))

    assert [(g.previous_close_time, g.missing_intervals) for g in series.gaps] == [(minute(450), 5)]
    restart = next(s for s in series.snapshots if s.gap_before)
    assert restart.open_time == minute(455)
    assert restart.bars_in_segment == 1
    assert all(getattr(restart, name) is None for name in INDICATOR_FIELDS)
    assert len(series.snapshots) == 95


async def test_zero_price_range_uses_the_fallback_tolerance() -> None:
    candles = flat(800)
    store = FakeCandleStore(candles)

    early = await run(store, indicator_query(300, 600))
    late = await run(store, indicator_query(400, 600))

    limits = tolerances(candles)
    assert limits["ema_50"] == Decimal("1e-22")
    report = compare(late.snapshots, early.snapshots)
    assert_within_tolerance(report, candles)
    assert report.max_relative["atr_14"] is None
    assert report.max_relative["macd_line"] is None
    assert late.snapshots[-1].rsi_14 == 50


async def test_near_zero_price_range_tolerance_is_never_zero() -> None:
    candles = flat(3)
    tiny = candles[1].model_copy(update={"high": Decimal("100.000000000000000000000000001")})

    limits = tolerances([candles[0], tiny])

    assert limits["ema_50"] == Decimal("1e-22")
    assert limits["rsi_14"] == Decimal("0.001")


async def test_adversarial_history_breaks_a_threshold_on_the_compared_range_only() -> None:
    """``1e-4 * R`` is empirical: R must cover the full history, not just the compared range."""
    candles = regime_change(800)
    store = FakeCandleStore(candles)

    early = await run(store, indicator_query(300, 600))
    late = await run(store, indicator_query(400, 600))

    assert early.metadata.calculation_start == minute(50)
    assert late.metadata.calculation_start == minute(150)
    report = compare(late.snapshots, early.snapshots)
    worst = report.largest_absolute
    assert (worst.indicator, worst.open_time) == ("ema_50", minute(400)), report.describe()
    assert worst.relative is not None and worst.relative > 0, report.describe()
    # Measured on the compared candles (range 0.01), the threshold is far too strict.
    compared_only = tolerances(candles[400:600])
    assert compared_only["ema_50"] == Decimal("1e-6")
    assert report.max_absolute["ema_50"] > 100 * compared_only["ema_50"], report.describe()
    # Measured on the full history (range 10), it holds, but by a much smaller margin
    # than for a random walk.
    full_history = tolerances(candles[50:600])
    assert_within_tolerance(report, candles[50:600])
    assert report.max_absolute["ema_50"] > full_history["ema_50"] / 10, report.describe()
    # After both seeds the difference only decays, by (n - 1) / (n + 1) per candle.
    ema_50 = sorted(
        (d for d in report.deviations if d.indicator == "ema_50"), key=lambda d: d.open_time
    )
    ratio = ema_50[1].absolute / ema_50[0].absolute
    assert abs(ratio - Decimal(49) / Decimal(51)) < Decimal("1e-15")


async def test_adversarial_history_exceeds_the_threshold_for_a_slower_ema() -> None:
    """The thresholds are calibrated for the default periods; a slower EMA breaks them."""
    candles = regime_change(800)
    store = FakeCandleStore(candles)
    settings = IndicatorSettings(ema_slow=100)

    early = await run(store, indicator_query(300, 600), settings)
    late = await run(store, indicator_query(400, 600), settings)

    report = compare(late.snapshots, early.snapshots)
    worst = report.largest_absolute
    assert (worst.indicator, worst.open_time) == ("ema_50", minute(400)), report.describe()
    limit = tolerances(candles[50:600])["ema_50"]
    assert limit == Decimal("1e-3")
    assert report.max_absolute["ema_50"] > 10 * limit, report.describe()


# --- PostgreSQL -----------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await InstrumentRepository(session).add(
                Instrument(
                    id=BTC,
                    symbol="BTC-EUR",
                    base_asset="BTC",
                    quote_asset="EUR",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            )
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_postgres_series_matches_the_pure_engine_and_writes_nothing(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    candles = walk(320, skip=range(280, 283))
    async with sessions() as session, session.begin():
        await CandleRepository(session).add_finalized(candles)
    count = text("SELECT count(*) FROM ohlcv_candles")

    async with sessions() as session:
        before: int = (await session.execute(count)).scalar_one()
        series = await compute_indicators(session, indicator_query(260, 320))
        after: int = (await session.execute(count)).scalar_one()

    assert before == after == len(candles)
    expected = [s for s in compute_snapshots(candles[10:]).snapshots if s.open_time >= minute(260)]
    assert series.snapshots == tuple(expected)
    assert len(series.snapshots) == 57
    assert series.source == SOURCE
    assert series.metadata.calculation_start == minute(10)
    assert series.metadata.warmup_candle_count == 250
    assert [(g.next_open_time, g.missing_intervals) for g in series.gaps] == [(minute(283), 3)]
    assert all(isinstance(s.ema_9, Decimal) for s in series.snapshots if s.ema_9 is not None)
