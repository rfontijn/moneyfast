"""Historical candle API tests.

Validation tests need no database. Query tests need TEST_DATABASE_URL (postgresql+asyncpg://...).
"""

import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, get_args
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.market_data import CandleTimeframe
from app.core.config import SUPPORTED_CANDLE_TIMEFRAMES
from app.domain.market import (
    Instrument,
    InstrumentId,
    MarketTrade,
    MarketType,
    OHLCVCandle,
    TimeFrame,
)
from app.infrastructure.database import Base, get_database_session
from app.infrastructure.persistence import CandleRepository, InstrumentRepository
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.aggregator import CandleAggregator
from app.market_data.candles.history import MAX_CANDLE_LIMIT
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.writer import CandleWriter, SqlCandleStore
from app.market_data.events import TradeReceived, TradeStreamState, TradeStreamStatusChanged

pytestmark = pytest.mark.asyncio

URL = "/api/v1/market-data/candles"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
UNKNOWN = InstrumentId(UUID("00000000-0000-4000-8000-0000000000ff"))
SOURCE = "test-source"


def iso(value: datetime) -> str:
    return value.isoformat()


def params(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "instrument_id": str(BTC),
        "timeframe": "1m",
        "from": iso(T0),
        "to": iso(T0 + timedelta(hours=1)),
    }
    return values | overrides


def make_candle(
    minute: int = 0,
    timeframe: TimeFrame = TimeFrame.M1,
    **overrides: Any,
) -> OHLCVCandle:
    open_time = T0 + timedelta(minutes=minute)
    values: dict[str, Any] = {
        "instrument_id": BTC,
        "timeframe": timeframe,
        "open_time": open_time,
        "close_time": timeframe.interval_end(open_time),
        "open": Decimal("100.10"),
        "high": Decimal("101.00"),
        "low": Decimal("99.50"),
        "close": Decimal("100.80"),
        "volume": Decimal("12.345000000000000001"),
        "is_final": True,
        "source": SOURCE,
    }
    return OHLCVCandle(**(values | overrides))


async def test_api_timeframes_match_supported_candle_timeframes() -> None:
    assert set(get_args(CandleTimeframe)) == {tf.value for tf in SUPPORTED_CANDLE_TIMEFRAMES}


# --- Validation (no database) ------------------------------------------------------------


@pytest.fixture
def unused_session(app: FastAPI) -> Iterator[MagicMock]:
    session = MagicMock(spec=AsyncSession)
    session.get.side_effect = AssertionError("Invalid requests must not query the database")
    session.scalars.side_effect = AssertionError("Invalid requests must not query the database")
    app.dependency_overrides[get_database_session] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.pop(get_database_session, None)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"timeframe": "15m"}, "timeframe"),
        ({"timeframe": "1h"}, "timeframe"),
        ({"instrument_id": "not-a-uuid"}, "instrument_id"),
        ({"from": "2026-01-05T10:00:00"}, "from"),
        ({"to": "2026-01-05T11:00:00"}, "to"),
        ({"from": "yesterday"}, "from"),
        ({"limit": 0}, "limit"),
        ({"limit": MAX_CANDLE_LIMIT + 1}, "limit"),
        ({"limit": -5}, "limit"),
        ({"source": "Not Valid!"}, "source"),
    ],
)
async def test_invalid_parameters_are_rejected(
    client: AsyncClient, unused_session: MagicMock, overrides: dict[str, Any], message: str
) -> None:
    response = await client.get(URL, params=params(**overrides))

    assert response.status_code == 422
    assert message in str(response.json()["detail"])


@pytest.mark.parametrize("missing", ["instrument_id", "timeframe", "from", "to"])
async def test_required_parameters(
    client: AsyncClient, unused_session: MagicMock, missing: str
) -> None:
    query = params()
    del query[missing]

    response = await client.get(URL, params=query)

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("timeframe", "start", "end", "message"),
    [
        ("1m", T0, T0, "earlier"),
        ("1m", T0 + timedelta(minutes=1), T0, "earlier"),
        # The same instant written with another offset is still an empty range.
        ("1m", datetime.fromisoformat("2026-01-05T11:00:00+01:00"), T0, "earlier"),
        ("1m", T0, T0 + timedelta(days=7, minutes=1), "at most"),
        ("5m", T0, T0 + timedelta(days=35, minutes=5), "at most"),
    ],
)
async def test_invalid_time_ranges_are_rejected(
    client: AsyncClient,
    unused_session: MagicMock,
    timeframe: str,
    start: datetime,
    end: datetime,
    message: str,
) -> None:
    response = await client.get(
        URL, params=params(timeframe=timeframe, **{"from": iso(start), "to": iso(end)})
    )

    assert response.status_code == 422
    assert message in response.json()["detail"]


# --- PostgreSQL ----------------------------------------------------------------------------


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
            for instrument_id, base in ((BTC, "BTC"), (ETH, "ETH")):
                await InstrumentRepository(session).add(
                    Instrument(
                        id=instrument_id,
                        symbol=f"{base}-EUR",
                        base_asset=base,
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


@pytest_asyncio.fixture
async def db_client(
    app: FastAPI, client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> AsyncIterator[AsyncClient]:
    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_database_session] = session_dependency
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_database_session, None)


async def store(sessions: async_sessionmaker[AsyncSession], *candles: OHLCVCandle) -> None:
    async with sessions() as session, session.begin():
        await CandleRepository(session).add_finalized(candles)


def open_times(body: dict[str, Any]) -> list[str]:
    return [candle["open_time"] for candle in body["candles"]]


def z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def test_returns_1m_candles_with_exact_values(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in range(3)))

    response = await db_client.get(URL, params=params())

    assert response.status_code == 200
    body = response.json()
    assert body["instrument_id"] == str(BTC)
    assert body["timeframe"] == "1m"
    assert (body["from"], body["to"]) == (z(T0), z(T0 + timedelta(hours=1)))
    assert (body["source"], body["count"], body["has_more"], body["next_from"]) == (
        SOURCE,
        3,
        False,
        None,
    )
    first = body["candles"][0]
    assert first["open_time"] == z(T0)
    assert first["close_time"] == z(T0 + timedelta(minutes=1))
    assert set(first) == {
        "open_time",
        "close_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "source",
    }
    # Exact decimals are serialized as strings, never floats.
    for field, expected in (
        ("open", "100.10"),
        ("high", "101.00"),
        ("low", "99.50"),
        ("close", "100.80"),
        ("volume", "12.345000000000000001"),
    ):
        assert isinstance(first[field], str)
        assert Decimal(first[field]) == Decimal(expected)


async def test_returns_5m_candles(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(
        sessions,
        make_candle(0, TimeFrame.M5),
        make_candle(5, TimeFrame.M5),
        make_candle(0),  # a 1m candle must not leak into 5m results
    )

    response = await db_client.get(URL, params=params(timeframe="5m"))

    body = response.json()
    assert response.status_code == 200
    assert open_times(body) == [z(T0), z(T0 + timedelta(minutes=5))]
    assert body["candles"][0]["close_time"] == z(T0 + timedelta(minutes=5))


async def test_instruments_are_isolated(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(
        sessions,
        make_candle(0),
        make_candle(1, instrument_id=ETH, high=Decimal("3100"), close=Decimal("3000.5")),
        make_candle(2, instrument_id=ETH, high=Decimal("3100"), close=Decimal("3001.5")),
    )

    btc = (await db_client.get(URL, params=params())).json()
    eth = (await db_client.get(URL, params=params(instrument_id=str(ETH)))).json()

    assert open_times(btc) == [z(T0)]
    assert open_times(eth) == [z(T0 + timedelta(minutes=1)), z(T0 + timedelta(minutes=2))]
    assert [Decimal(c["close"]) for c in eth["candles"]] == [Decimal("3000.5"), Decimal("3001.5")]


async def test_empty_range_returns_empty_collection(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, make_candle(120))

    response = await db_client.get(URL, params=params())

    assert response.status_code == 200
    body = response.json()
    assert (body["count"], body["candles"], body["has_more"], body["source"]) == (
        0,
        [],
        False,
        None,
    )


async def test_unknown_instrument_returns_404(db_client: AsyncClient) -> None:
    response = await db_client.get(URL, params=params(instrument_id=str(UNKNOWN)))

    assert response.status_code == 404
    assert str(UNKNOWN) in response.json()["detail"]


async def test_from_is_inclusive_and_to_is_exclusive(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in range(5)))

    response = await db_client.get(
        URL,
        params=params(
            **{"from": iso(T0 + timedelta(minutes=1)), "to": iso(T0 + timedelta(minutes=4))}
        ),
    )

    assert open_times(response.json()) == [
        z(T0 + timedelta(minutes=minute)) for minute in (1, 2, 3)
    ]


async def test_candle_open_before_from_is_excluded_even_if_it_overlaps(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, make_candle(0, TimeFrame.M5), make_candle(5, TimeFrame.M5))

    response = await db_client.get(
        URL, params=params(timeframe="5m", **{"from": iso(T0 + timedelta(minutes=2))})
    )

    assert open_times(response.json()) == [z(T0 + timedelta(minutes=5))]


async def test_limit_pages_in_order(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in (4, 0, 3, 1, 2)))

    first = (await db_client.get(URL, params=params(limit=2))).json()
    second = (
        await db_client.get(URL, params=params(limit=2, **{"from": first["next_from"]}))
    ).json()
    last = (
        await db_client.get(URL, params=params(limit=2, **{"from": second["next_from"]}))
    ).json()

    assert open_times(first) == [z(T0), z(T0 + timedelta(minutes=1))]
    assert (first["count"], first["has_more"], first["next_from"]) == (
        2,
        True,
        z(T0 + timedelta(minutes=2)),
    )
    assert open_times(second) == [z(T0 + timedelta(minutes=2)), z(T0 + timedelta(minutes=3))]
    assert open_times(last) == [z(T0 + timedelta(minutes=4))]
    assert (last["has_more"], last["next_from"]) == (False, None)


async def test_maximum_limit_is_accepted(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in range(MAX_CANDLE_LIMIT + 5)))

    body = (
        await db_client.get(
            URL, params=params(limit=MAX_CANDLE_LIMIT, to=iso(T0 + timedelta(days=1)))
        )
    ).json()

    assert body["count"] == MAX_CANDLE_LIMIT
    assert body["has_more"] is True
    assert body["next_from"] == z(T0 + timedelta(minutes=MAX_CANDLE_LIMIT))
    times = open_times(body)
    assert times == sorted(times)
    assert len(set(times)) == MAX_CANDLE_LIMIT


async def test_default_limit_is_500(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in range(501)))

    body = (await db_client.get(URL, params=params(to=iso(T0 + timedelta(days=1))))).json()

    assert (body["count"], body["has_more"]) == (500, True)


async def test_timestamps_with_offsets_are_normalized_to_utc(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, *(make_candle(minute) for minute in range(3)))

    # 11:01+01:00 == 10:01Z, 05:03-05:00 == 10:03Z
    response = await db_client.get(
        URL,
        params=params(**{"from": "2026-01-05T11:01:00+01:00", "to": "2026-01-05T05:03:00-05:00"}),
    )

    body = response.json()
    assert (body["from"], body["to"]) == (
        z(T0 + timedelta(minutes=1)),
        z(T0 + timedelta(minutes=3)),
    )
    assert open_times(body) == [z(T0 + timedelta(minutes=1)), z(T0 + timedelta(minutes=2))]


async def test_gaps_are_not_filled_with_synthetic_candles(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, make_candle(0), make_candle(1), make_candle(4))

    body = (await db_client.get(URL, params=params())).json()

    assert open_times(body) == [z(T0), z(T0 + timedelta(minutes=1)), z(T0 + timedelta(minutes=4))]
    assert all(Decimal(c["volume"]) > 0 for c in body["candles"])


async def test_multiple_sources_require_explicit_source(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, make_candle(0), make_candle(0, source="other"), make_candle(1))

    ambiguous = await db_client.get(URL, params=params())
    other = (await db_client.get(URL, params=params(source="other"))).json()
    main = (await db_client.get(URL, params=params(source=SOURCE))).json()

    assert ambiguous.status_code == 409
    assert ambiguous.json()["detail"]["sources"] == ["other", SOURCE]
    assert (other["source"], open_times(other)) == ("other", [z(T0)])
    assert (main["source"], open_times(main)) == (SOURCE, [z(T0), z(T0 + timedelta(minutes=1))])


async def test_unknown_source_returns_empty_collection(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await store(sessions, make_candle(0))

    body = (await db_client.get(URL, params=params(source="nobody"))).json()

    assert (body["source"], body["count"], body["candles"]) == ("nobody", 0, [])


async def test_open_intervals_are_never_returned(
    db_client: AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    now = [T0]
    bus = MarketDataEventBus()
    service = CandleAggregationService(
        bus,
        CandleAggregator((TimeFrame.M1, TimeFrame.M5), timedelta(seconds=5)),
        CandleWriter(SqlCandleStore(sessions), batch_size=10, flush_interval=timedelta(seconds=5)),
        clock=lambda: now[0],
    )
    service.subscribe()
    bus.publish(TradeStreamStatusChanged(BTC, SOURCE, TradeStreamState.LIVE, T0, "subscribed"))
    for index, second in enumerate((1, 61)):
        trade = MarketTrade(
            instrument_id=BTC,
            trade_id=f"t{index}",
            price=Decimal("100.5"),
            quantity=Decimal("0.5"),
            timestamp=T0 + timedelta(seconds=second),
            source=SOURCE,
        )
        bus.publish(TradeReceived(trade=trade, received_at=trade.timestamp))

    # Minute 1 and the first 5m interval are still open when the service stops.
    now[0] = T0 + timedelta(minutes=1, seconds=30)
    await service.stop()

    one = (await db_client.get(URL, params=params())).json()
    five = (await db_client.get(URL, params=params(timeframe="5m"))).json()

    assert open_times(one) == [z(T0)]
    assert five["candles"] == []


async def test_repository_rejects_non_finalized_candles(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    open_candle = make_candle(0, is_final=False)

    with pytest.raises(ValueError, match="final"):
        await store(sessions, open_candle)
