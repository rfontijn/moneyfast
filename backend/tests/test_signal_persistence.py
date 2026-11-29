"""PostgreSQL tests for signal persistence. Need TEST_DATABASE_URL (postgresql+asyncpg://...)."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import Instrument, InstrumentId, MarketType, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
from app.infrastructure.database import Base
from app.infrastructure.persistence import InstrumentRepository, SignalRecord, SignalRepository
from app.infrastructure.persistence.signal_repository import _signal_row
from app.signals import ScoreComponents, Signal, SignalEngine
from app.strategies import EmaTrendRsiConfig, EmaTrendRsiStrategy, StrategyInput, registry

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
UNKNOWN = InstrumentId(UUID("00000000-0000-4000-8000-0000000000ff"))
SCAN_ID = UUID("00000000-0000-4000-8000-0000000000aa")
SOURCE = "test-source"
OTHER_STRATEGY = "other_strategy"


def make_signal(
    minute: int = 0,
    *,
    config: EmaTrendRsiConfig | None = None,
    close: str = "105.25",
    atr_14: str = "2",
    **changes: Any,
) -> Signal:
    """A LONG signal of ``ema_trend_rsi`` for the 1m candle opened ``minute`` after T0."""
    open_time = T0 + timedelta(minutes=minute)
    close_time = open_time + timedelta(minutes=1)
    price = Decimal(close)
    candle = OHLCVCandle(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        open_time=open_time,
        close_time=close_time,
        open=price,
        high=price + Decimal("0.5"),
        low=price - Decimal("0.5"),
        close=price,
        volume=Decimal("12.5"),
        is_final=True,
        source=SOURCE,
    )
    snapshot = IndicatorSnapshot(
        instrument_id=BTC,
        timeframe=TimeFrame.M1,
        source=SOURCE,
        open_time=open_time,
        close_time=close_time,
        segment_start=open_time - timedelta(minutes=99),
        bars_in_segment=100,
        gap_before=False,
        ema_9=Decimal("104.5"),
        ema_20=Decimal("103.25"),
        ema_50=Decimal("100.125"),
        rsi_14=Decimal("61.5"),
        macd_histogram=Decimal("0.4"),
        volume_sma_20=Decimal("10"),
        atr_14=Decimal(atr_14),
    )
    strategy_input = StrategyInput(candle=candle, indicators=snapshot)
    evaluation = EmaTrendRsiStrategy(config).evaluate(strategy_input)
    signal = SignalEngine().generate(strategy_input, evaluation).signal
    assert signal is not None
    return signal.model_copy(update=changes)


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


@pytest.fixture
def other_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register a second strategy id so filters can be tested with real mapping."""
    monkeypatch.setitem(registry._CONFIG_TYPES, (OTHER_STRATEGY, "1.0.0"), EmaTrendRsiConfig)


async def add(sessions: async_sessionmaker[AsyncSession], *signals: Signal) -> tuple[int, int]:
    async with sessions() as session, session.begin():
        result = await SignalRepository(session).add_signals(signals, SCAN_ID)
    return result.inserted, result.duplicates


async def page(
    sessions: async_sessionmaker[AsyncSession],
    start: datetime = T0,
    end: datetime = T0 + timedelta(hours=1),
    limit: int = 100,
    **filters: str,
) -> list[Signal]:
    async with sessions() as session:
        return await SignalRepository(session).list_page(
            BTC, TimeFrame.M1, start, end, limit, **filters
        )


async def row_count(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        return int(await session.scalar(select(func.count()).select_from(SignalRecord)) or 0)


async def test_round_trip_is_exact(sessions: async_sessionmaker[AsyncSession]) -> None:
    signal = make_signal(config=EmaTrendRsiConfig(rsi_max=Decimal("65.5")))

    assert await add(sessions, signal) == (1, 0)
    (stored,) = await page(sessions)

    assert stored == signal
    assert stored.signal_time == stored.candle_close_time == T0 + timedelta(minutes=1)
    assert stored.strategy_config == EmaTrendRsiConfig(rsi_max=Decimal("65.5"))
    assert stored.signal_config == signal.signal_config
    # JSON keeps the exact decimal text and order; NUMERIC keeps the exact value.
    assert [(name, str(value)) for name, value in stored.supporting_indicators] == [
        (name, str(value)) for name, value in signal.supporting_indicators
    ]
    assert stored.reference_entry_price == Decimal("105.25")
    assert stored.stop_loss == Decimal("102.25")
    assert stored.take_profit == Decimal("111.25")
    assert stored.explanation == signal.explanation
    async with sessions() as session:
        record = await session.scalar(select(SignalRecord))
    assert record is not None
    assert record.scan_id == SCAN_ID
    assert record.strategy_config["rsi_max"] == "65.5"
    assert record.signal_config == {"atr_stop_multiplier": "1.5", "reward_risk_ratio": "2.0"}


async def test_duplicate_is_counted_and_not_stored(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = make_signal()
    await add(sessions, first)

    assert await add(sessions, make_signal(explanation="changed"), make_signal(1)) == (1, 1)

    assert await row_count(sessions) == 2
    assert (await page(sessions))[0] == first


async def test_valid_signals_are_stored_and_invalid_ones_rejected(
    sessions: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    first = make_signal(0)
    await add(sessions, first)
    batch = (
        make_signal(0, explanation="changed"),  # duplicate of the stored signal
        # model_copy skips validation, so these reach the repository's own checks.
        make_signal(1).model_copy(update={"risk_per_unit": Decimal("3.0000000000000000001")}),
        make_signal(2).model_copy(
            update={
                "score_components": ScoreComponents.model_construct(
                    trend=Decimal("1.5"), volume=Decimal("0.625"), rsi=Decimal("1")
                )
            }
        ),
        make_signal(3).model_copy(update={"take_profit": Decimal("100")}),
        make_signal(4),
    )

    async with sessions() as session, session.begin():
        result = await SignalRepository(session).add_signals(batch, SCAN_ID)

    assert (result.inserted, result.duplicates, result.rejected) == (1, 1, 3)
    stored = await page(sessions)
    assert stored == [first, batch[-1]]
    rejected = [
        r for r in caplog.records if getattr(r, "event", None) == "signals.persist_rejected"
    ]
    assert [getattr(r, "reason") for r in rejected] == [
        "numeric_not_exact:risk_per_unit",
        "score_out_of_range:score_trend",
        "price_levels_invalid",
    ]
    assert all(getattr(r, "instrument_id") == str(BTC) for r in rejected)
    assert all(r.getMessage() == "Signal rejected" for r in rejected)


async def test_round_trip_with_18_decimals_is_exact(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    signal = make_signal(atr_14="1.234567890123456789012345")
    assert signal.risk_per_unit == Decimal("1.851851835185185184")

    assert await add(sessions, signal) == (1, 0)
    (stored,) = await page(sessions)

    assert stored == signal
    assert str(stored.risk_per_unit) == "1.851851835185185184"
    assert str(stored.stop_loss) == "103.398148164814814816"
    assert str(stored.take_profit) == "108.953703670370370368"
    assert dict(stored.supporting_indicators)["atr_14"] == Decimal("1.234567890123456789012345")


@pytest.mark.parametrize(
    "changes",
    [
        {"direction": "short"},
        {"technical_score": -1},
        {"technical_score": 101},
        {"score_trend": Decimal("-0.1")},
        {"score_volume": Decimal("1.1")},
        {"score_rsi": Decimal("1.000000000000000001")},
        {"stop_loss": Decimal("0")},
        {"stop_loss": Decimal("105.25")},
        {"take_profit": Decimal("105.25")},
    ],
)
async def test_check_constraints_are_enforced(
    sessions: async_sessionmaker[AsyncSession], changes: dict[str, Any]
) -> None:
    row = _signal_row(make_signal(), SCAN_ID) | changes

    with pytest.raises(IntegrityError):
        async with sessions() as session, session.begin():
            await session.execute(insert(SignalRecord).values(row))

    assert await row_count(sessions) == 0


async def test_unknown_instrument_is_rejected(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(IntegrityError):
        await add(sessions, make_signal(instrument_id=UNKNOWN))

    assert await row_count(sessions) == 0


def at(minute: int, **changes: Any) -> Signal:
    """Copy of the base signal moved to another candle, keeping its times consistent."""
    open_time = T0 + timedelta(minutes=minute)
    close_time = open_time + timedelta(minutes=1)
    return make_signal().model_copy(
        update={
            "candle_open_time": open_time,
            "candle_close_time": close_time,
            "signal_time": close_time,
            **changes,
        }
    )


def keys(signals: list[Signal]) -> list[tuple[int, str, str]]:
    """(signal minute after T0, source, strategy) per signal."""
    return [
        (int((s.signal_time - T0) / timedelta(minutes=1)), s.source, s.strategy_id)
        for s in signals
    ]


async def test_list_page_orders_by_time_source_and_strategy(
    sessions: async_sessionmaker[AsyncSession], other_strategy: None
) -> None:
    await add(
        sessions,
        at(3),
        at(1, source="b-source"),
        at(1, strategy_id=OTHER_STRATEGY),
        at(1),
        at(0),
        at(2),
    )

    assert keys(await page(sessions)) == [
        (1, SOURCE, "ema_trend_rsi"),
        (2, "b-source", "ema_trend_rsi"),
        (2, SOURCE, "ema_trend_rsi"),
        (2, SOURCE, OTHER_STRATEGY),
        (3, SOURCE, "ema_trend_rsi"),
        (4, SOURCE, "ema_trend_rsi"),
    ]


async def test_list_page_start_is_inclusive_and_end_exclusive(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add(sessions, *(at(minute) for minute in range(5)))

    selected = await page(sessions, T0 + timedelta(minutes=2), T0 + timedelta(minutes=4))

    assert [minute for minute, _, _ in keys(selected)] == [2, 3]


async def test_list_page_limit_and_filters(
    sessions: async_sessionmaker[AsyncSession], other_strategy: None
) -> None:
    await add(
        sessions,
        at(0),
        at(1),
        at(1, source="b-source"),
        at(2, strategy_id=OTHER_STRATEGY),
    )

    assert keys(await page(sessions, limit=2)) == [
        (1, SOURCE, "ema_trend_rsi"),
        (2, "b-source", "ema_trend_rsi"),
    ]
    assert keys(await page(sessions, source="b-source")) == [(2, "b-source", "ema_trend_rsi")]
    assert keys(await page(sessions, strategy_id=OTHER_STRATEGY)) == [(3, SOURCE, OTHER_STRATEGY)]
    assert keys(await page(sessions, source=SOURCE, strategy_id="ema_trend_rsi")) == [
        (1, SOURCE, "ema_trend_rsi"),
        (2, SOURCE, "ema_trend_rsi"),
    ]


async def test_list_page_rejects_naive_times_and_non_positive_limits(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    naive = datetime(2026, 1, 5, 10, 0)

    with pytest.raises(ValueError, match="timezone-aware"):
        await page(sessions, start=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        await page(sessions, end=naive)
    with pytest.raises(ValueError, match="limit"):
        await page(sessions, limit=0)
