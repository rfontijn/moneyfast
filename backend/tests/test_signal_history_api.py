"""Signal history API tests with stubbed repositories (no database)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Self
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import InstrumentId, OHLCVCandle, TimeFrame
from app.indicators.models import IndicatorSnapshot
from app.infrastructure.database import get_database_session
from app.signals import Signal, SignalEngine
from app.signals.history import MAX_SIGNAL_LIMIT
from app.strategies import EmaTrendRsiStrategy, StrategyInput

pytestmark = pytest.mark.asyncio

URL = "/api/v1/signals/history"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
UNKNOWN = InstrumentId(UUID("00000000-0000-4000-8000-0000000000ff"))
SOURCE = "bitvavo"


def iso(value: datetime) -> str:
    return value.isoformat()


def z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def params(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "instrument_id": str(BTC),
        "timeframe": "1m",
        "from": iso(T0),
        "to": iso(T0 + timedelta(hours=1)),
    }
    return values | overrides


def make_signal(minute: int, **changes: Any) -> Signal:
    """LONG signal of the 1m candle opened ``minute`` after T0 (signal time one minute later)."""
    open_time = T0 + timedelta(minutes=minute)
    close_time = open_time + timedelta(minutes=1)
    candle = OHLCVCandle(
        instrument_id=BTC,
        source=SOURCE,
        timeframe=TimeFrame.M1,
        open_time=open_time,
        close_time=close_time,
        open=Decimal("105"),
        high=Decimal("105.5"),
        low=Decimal("104.5"),
        close=Decimal("105"),
        volume=Decimal("12"),
        is_final=True,
    )
    snapshot = IndicatorSnapshot(
        instrument_id=BTC,
        source=SOURCE,
        timeframe=TimeFrame.M1,
        open_time=open_time,
        close_time=close_time,
        segment_start=open_time - timedelta(minutes=99),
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
    strategy_input = StrategyInput(candle=candle, indicators=snapshot)
    evaluation = EmaTrendRsiStrategy().evaluate(strategy_input)
    signal = SignalEngine().generate(strategy_input, evaluation).signal
    assert signal is not None
    return signal.model_copy(update=changes)


class FakeTransaction:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class FakeDatabase:
    """Stands in for the session and both repositories used by the history query."""

    def __init__(self) -> None:
        self.signals: list[Signal] = []
        self.instruments = {BTC}
        self.statements: list[str] = []
        self.list_calls: list[dict[str, Any]] = []

    # Session
    def begin(self) -> FakeTransaction:
        self.statements.append("BEGIN")
        return FakeTransaction()

    async def execute(self, statement: object) -> None:
        self.statements.append(str(statement))

    # Repositories
    def repository(self, session: object) -> Self:
        assert session is self
        return self

    async def get(self, instrument_id: InstrumentId) -> object | None:
        return object() if instrument_id in self.instruments else None

    async def list_page(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime,
        limit: int,
        source: str | None = None,
        strategy_id: str | None = None,
    ) -> list[Signal]:
        self.list_calls.append(
            {
                "start": start,
                "end": end,
                "limit": limit,
                "source": source,
                "strategy_id": strategy_id,
            }
        )
        rows = [
            signal
            for signal in self.signals
            if signal.instrument_id == instrument_id
            and signal.timeframe is timeframe
            and start <= signal.signal_time < end
            and (source is None or signal.source == source)
            and (strategy_id is None or signal.strategy_id == strategy_id)
        ]
        rows.sort(key=lambda s: (s.signal_time, s.source, s.strategy_id, s.strategy_version))
        return rows[:limit]


@pytest.fixture
def database(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDatabase]:
    fake = FakeDatabase()
    monkeypatch.setattr("app.signals.history.InstrumentRepository", fake.repository)
    monkeypatch.setattr("app.signals.history.SignalRepository", fake.repository)
    app.dependency_overrides[get_database_session] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_database_session, None)


@pytest.fixture
def unused_session(app: FastAPI) -> Iterator[MagicMock]:
    session = MagicMock(spec=AsyncSession)
    for name in ("begin", "execute", "get", "scalar", "scalars"):
        getattr(session, name).side_effect = AssertionError(
            "Invalid requests must not query the database"
        )
    app.dependency_overrides[get_database_session] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.pop(get_database_session, None)


def signal_times(body: dict[str, Any]) -> list[str]:
    return [item["signal_time"] for item in body["items"]]


async def test_history_returns_signals_with_decimal_strings(
    client: AsyncClient, database: FakeDatabase
) -> None:
    database.signals = [make_signal(minute) for minute in (2, 0, 1)]

    response = await client.get(URL, params=params(source=SOURCE, strategy_id="ema_trend_rsi"))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"from", "to", "limit", "items", "has_more", "next_from"}
    assert (body["from"], body["to"], body["limit"]) == (z(T0), z(T0 + timedelta(hours=1)), 500)
    assert (body["has_more"], body["next_from"]) == (False, None)
    assert signal_times(body) == [z(T0 + timedelta(minutes=m)) for m in (1, 2, 3)]
    item = body["items"][0]
    assert item["direction"] == "long"
    assert item["reference_entry_price"] == "105"
    assert item["risk_per_unit"] == "3.0"
    assert item["stop_loss"] == "102.0"
    assert item["take_profit"] == "111.00"
    assert item["technical_score"] == "87"
    assert item["score_components"] == {"trend": "1", "volume": "0.6", "rsi": "1"}
    assert item["supporting_indicators"][-1] == ["atr_14", "2"]
    assert item["strategy_config"] == {
        "rsi_min": "50",
        "rsi_max": "70",
        "exit_rsi": "75",
        "min_relative_volume": "1.0",
    }
    assert item["signal_config"] == {"atr_stop_multiplier": "1.5", "reward_risk_ratio": "2.0"}
    (call,) = database.list_calls
    assert call == {
        "start": T0,
        "end": T0 + timedelta(hours=1),
        "limit": 501,
        "source": SOURCE,
        "strategy_id": "ema_trend_rsi",
    }
    assert database.statements == ["BEGIN", "SET TRANSACTION READ ONLY"]


async def test_history_pages_with_has_more_and_next_from(
    client: AsyncClient, database: FakeDatabase
) -> None:
    database.signals = [make_signal(minute) for minute in range(5)]

    first = (await client.get(URL, params=params(limit=2))).json()
    second = (await client.get(URL, params=params(limit=2, **{"from": first["next_from"]}))).json()
    last = (await client.get(URL, params=params(limit=2, **{"from": second["next_from"]}))).json()

    assert signal_times(first) == [z(T0 + timedelta(minutes=m)) for m in (1, 2)]
    assert (first["limit"], first["has_more"], first["next_from"]) == (
        2,
        True,
        z(T0 + timedelta(minutes=3)),
    )
    assert signal_times(second) == [z(T0 + timedelta(minutes=m)) for m in (3, 4)]
    assert signal_times(last) == [z(T0 + timedelta(minutes=5))]
    assert (last["has_more"], last["next_from"]) == (False, None)


async def test_page_never_splits_signals_with_the_same_time(
    client: AsyncClient, database: FakeDatabase
) -> None:
    database.signals = [make_signal(0), make_signal(1), make_signal(1, source="other")]

    first = (await client.get(URL, params=params(limit=2))).json()
    second = (await client.get(URL, params=params(limit=2, **{"from": first["next_from"]}))).json()

    assert signal_times(first) == [z(T0 + timedelta(minutes=1))]
    assert (first["has_more"], first["next_from"]) == (True, z(T0 + timedelta(minutes=2)))
    assert [(i["signal_time"], i["source"]) for i in second["items"]] == [
        (z(T0 + timedelta(minutes=2)), SOURCE),
        (z(T0 + timedelta(minutes=2)), "other"),
    ]
    assert second["has_more"] is False


async def test_more_signals_with_one_time_than_limit_is_rejected(
    client: AsyncClient, database: FakeDatabase
) -> None:
    database.signals = [make_signal(0), make_signal(0, source="other")]

    response = await client.get(URL, params=params(limit=1))

    assert response.status_code == 422
    assert "increase limit" in response.json()["detail"]


async def test_unknown_instrument_returns_404(client: AsyncClient, database: FakeDatabase) -> None:
    response = await client.get(URL, params=params(instrument_id=str(UNKNOWN)))

    assert response.status_code == 404
    assert str(UNKNOWN) in response.json()["detail"]
    assert database.list_calls == []


async def test_empty_range_returns_empty_items(client: AsyncClient, database: FakeDatabase) -> None:
    body = (await client.get(URL, params=params())).json()

    assert (body["items"], body["has_more"], body["next_from"]) == ([], False, None)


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
        ({"limit": MAX_SIGNAL_LIMIT + 1}, "limit"),
        ({"limit": -5}, "limit"),
        ({"source": "Not Valid!"}, "source"),
        ({"strategy_id": "Not Valid!"}, "strategy_id"),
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


async def test_history_is_documented(client: AsyncClient) -> None:
    schema = (await client.get("/openapi.json")).json()

    assert "/api/v1/signals/history" in schema["paths"]
    assert "SignalHistory" in schema["components"]["schemas"]
