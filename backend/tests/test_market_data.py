from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.core.config import ConfigurationError, Settings, load_settings
from app.domain.market import Instrument, MarketTrade, MarketType, TimeFrame, TradeSide
from app.market_data.backoff import BackoffPolicy, ExponentialBackoff
from app.market_data.bus import MarketDataEventBus
from app.market_data.candles.service import CandleAggregationService
from app.market_data.candles.status import CandleAggregationStatus, PersistenceStatus
from app.market_data.channels import MarketDataChannel
from app.market_data.events import TradeReceived
from app.market_data.providers.bitvavo import BitvavoAdapterConfig, BitvavoMarketDataAdapter
from app.market_data.service import (
    MarketDataService,
    create_market_data_service,
    get_market_data_service,
)
from app.market_data.status import ConnectionState, ProviderDiagnostics, ProviderStatus

T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


def make_event(trade_id: str = "1") -> TradeReceived:
    instrument = Instrument(
        symbol="BTC-EUR", base_asset="BTC", quote_asset="EUR", market_type=MarketType.CRYPTO_SPOT
    )
    trade = MarketTrade(
        instrument_id=instrument.id,
        trade_id=trade_id,
        price=Decimal("1"),
        quantity=Decimal("1"),
        timestamp=T0,
        side=TradeSide.BUY,
        source="test",
    )
    return TradeReceived(trade=trade, received_at=T0)


# -- configuration ------------------------------------------------------------------------


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "DATABASE_HOST": "db",
        "DATABASE_NAME": "test",
        "DATABASE_USER": "test",
        "DATABASE_PASSWORD": "not-a-real-credential",
    }.items():
        monkeypatch.setenv(name, value)


def test_market_data_is_disabled_by_default(environment: None) -> None:
    settings = load_settings()

    assert settings.bitvavo_enabled is False
    assert settings.bitvavo_ws_url == "wss://ws.bitvavo.com/v2/"
    assert settings.bitvavo_channels == {"ticker", "trades", "order_book"}
    assert settings.candle_aggregation_enabled is False


def test_candle_timeframes_are_parsed_from_csv(
    environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANDLE_TIMEFRAMES", " 5m,1m,5m ")

    assert load_settings().candle_timeframes == (TimeFrame.M1, TimeFrame.M5)


def test_markets_and_channels_are_parsed_from_csv(
    environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BITVAVO_ENABLED", "true")
    monkeypatch.setenv("BITVAVO_MARKETS", " btc-eur, ETH-EUR ,BTC-EUR,")
    monkeypatch.setenv("BITVAVO_CHANNELS", "ticker,order_book")

    settings = load_settings()
    config = BitvavoAdapterConfig.from_settings(settings)

    assert settings.bitvavo_markets == ("BTC-EUR", "ETH-EUR")
    assert config.channels == {MarketDataChannel.TICKER, MarketDataChannel.ORDER_BOOK}
    assert config.markets == ("BTC-EUR", "ETH-EUR")


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        ({"BITVAVO_ENABLED": "true"}, "BITVAVO_MARKETS is required"),
        ({"BITVAVO_MARKETS": "BTCEUR"}, "BITVAVO_MARKETS"),
        ({"BITVAVO_CHANNELS": "ticker,candles"}, "BITVAVO_CHANNELS"),
        ({"BITVAVO_CHANNELS": ""}, "at least one channel"),
        ({"BITVAVO_WS_URL": "https://ws.bitvavo.com/v2/"}, "BITVAVO_WS_URL"),
        (
            {"BITVAVO_ORDER_BOOK_DEPTH": "50", "BITVAVO_ORDER_BOOK_SNAPSHOT_DEPTH": "10"},
            "SNAPSHOT_DEPTH",
        ),
        (
            {
                "BITVAVO_RECONNECT_INITIAL_DELAY_SECONDS": "30",
                "BITVAVO_RECONNECT_MAX_DELAY_SECONDS": "5",
            },
            "MAX_DELAY",
        ),
        ({"CANDLE_TIMEFRAMES": "1m,15m"}, "CANDLE_TIMEFRAMES"),
        ({"CANDLE_TIMEFRAMES": ""}, "CANDLE_TIMEFRAMES"),
        ({"CANDLE_ALLOWED_LATENESS_SECONDS": "-1"}, "CANDLE_ALLOWED_LATENESS_SECONDS"),
        (
            {
                "CANDLE_AGGREGATION_ENABLED": "true",
                "BITVAVO_ENABLED": "true",
                "BITVAVO_MARKETS": "BTC-EUR",
                "BITVAVO_CHANNELS": "ticker",
            },
            "trades channel",
        ),
    ],
)
def test_invalid_market_data_configuration_is_rejected(
    environment: None, monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], expected: str
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ConfigurationError, match=expected):
        load_settings()


def test_websocket_url_with_credentials_is_rejected_without_echoing_them(
    environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BITVAVO_WS_URL", "wss://user:hunter2@ws.bitvavo.com/v2/")

    with pytest.raises(ConfigurationError) as error:
        load_settings()

    assert "BITVAVO_WS_URL" in str(error.value)
    assert "hunter2" not in str(error.value)


# -- backoff ------------------------------------------------------------------------------


def test_backoff_grows_exponentially_and_is_capped() -> None:
    backoff = ExponentialBackoff(
        BackoffPolicy(initial_delay=1, max_delay=10, multiplier=2), lambda: 1.0
    )

    assert [backoff.next_delay() for _ in range(6)] == [1, 2, 4, 8, 10, 10]
    backoff.reset()
    assert backoff.next_delay() == 1


def test_backoff_jitter_keeps_a_minimum_delay() -> None:
    backoff = ExponentialBackoff(BackoffPolicy(initial_delay=2, max_delay=2), lambda: 0.0)

    assert backoff.next_delay() == 1


@pytest.mark.parametrize(
    "arguments",
    [{"initial_delay": 0}, {"initial_delay": 5, "max_delay": 1}, {"multiplier": 0.5}],
)
def test_invalid_backoff_policy(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        BackoffPolicy(**arguments)


# -- event bus ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bus_fans_out_to_every_subscriber() -> None:
    bus = MarketDataEventBus()
    first, second = bus.subscribe("first"), bus.subscribe("second")
    event = make_event()

    bus.publish(event)

    assert await first.get() is event
    assert second.get_nowait() is event
    assert bus.published == 1


@pytest.mark.asyncio
async def test_full_subscriber_drops_events_without_blocking_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bus = MarketDataEventBus()
    slow, fast = bus.subscribe("slow", max_queue_size=1), bus.subscribe("fast")

    for index in range(3):
        bus.publish(make_event(str(index)))

    assert slow.qsize() == 1 and slow.dropped == 2
    assert fast.qsize() == 3 and fast.dropped == 0
    assert [r.message for r in caplog.records].count(
        "Market-data subscriber queue is full; dropping events"
    ) == 1


@pytest.mark.asyncio
async def test_unsubscribed_queue_receives_nothing() -> None:
    bus = MarketDataEventBus()
    async with bus.subscription("scoped") as subscription:
        bus.publish(make_event())
    bus.publish(make_event("2"))

    assert subscription.qsize() == 1
    bus.unsubscribe(subscription)  # idempotent


# -- service and API -----------------------------------------------------------------------


class FakeProvider:
    def __init__(self, source: str, calls: list[str], fail_stop: bool = False) -> None:
        self.source = source
        self._calls = calls
        self._fail_stop = fail_stop

    async def start(self) -> None:
        self._calls.append(f"start:{self.source}")

    async def stop(self) -> None:
        self._calls.append(f"stop:{self.source}")
        if self._fail_stop:
            raise RuntimeError("boom")

    def status(self) -> ProviderStatus:
        return ProviderStatus(
            source=self.source,
            state=ConnectionState.CONNECTED,
            connected_since=T0,
            last_message_at=T0,
            last_subscription_at=T0,
            reconnect_count=0,
            last_error=None,
            next_reconnect_at=None,
            markets=(),
            diagnostics=ProviderDiagnostics(),
        )


@pytest.mark.asyncio
async def test_service_stops_providers_in_reverse_order_even_on_failure() -> None:
    calls: list[str] = []
    service = MarketDataService(
        MarketDataEventBus(), [FakeProvider("a", calls), FakeProvider("b", calls, fail_stop=True)]
    )

    await service.start()
    await service.stop()

    assert calls == ["start:a", "start:b", "stop:b", "stop:a"]
    assert [status.source for status in service.statuses()] == ["a", "b"]


@pytest.mark.asyncio
async def test_provider_and_aggregation_lifecycles_are_independently_reusable() -> None:
    calls: list[str] = []

    class FakeAggregation:
        def __init__(self) -> None:
            self.writer = MagicMock()
            self.writer.pending = 0

        async def start(self) -> None:
            calls.append("aggregation_start")

        async def stop(self) -> None:
            calls.append("aggregation_stop")

        async def pause(self) -> None:
            calls.append("aggregation_stop")

    service = MarketDataService(
        MarketDataEventBus(),
        [FakeProvider("provider", calls)],
        FakeAggregation(),  # type: ignore[arg-type]
    )

    await service.start_aggregation()
    await service.start_providers()
    await service.stop_providers()
    await service.stop_aggregation()
    await service.start_aggregation()
    await service.start_providers()
    await service.stop_providers()
    await service.stop_aggregation()

    assert calls == [
        "aggregation_start",
        "start:provider",
        "stop:provider",
        "aggregation_stop",
        "aggregation_start",
        "start:provider",
        "stop:provider",
        "aggregation_stop",
    ]


def test_service_factory_creates_bitvavo_adapter_only_when_enabled(settings: Settings) -> None:
    disabled = create_market_data_service(settings, MagicMock())
    enabled = create_market_data_service(
        settings.model_copy(update={"bitvavo_enabled": True, "bitvavo_markets": ("BTC-EUR",)}),
        MagicMock(),
    )

    assert disabled.providers == ()
    (provider,) = enabled.providers
    assert isinstance(provider, BitvavoMarketDataAdapter)
    assert provider.state is ConnectionState.STOPPED
    assert disabled.candles is None and enabled.candles is None


@pytest.mark.asyncio
async def test_service_factory_creates_candle_aggregation_when_enabled(settings: Settings) -> None:
    service = create_market_data_service(
        settings.model_copy(update={"candle_aggregation_enabled": True}), MagicMock()
    )

    assert service.candles is not None
    await service.start()
    status = service.candle_status()
    await service.stop()

    assert status is not None
    assert status.timeframes == (TimeFrame.M1, TimeFrame.M5)
    assert status.series == ()
    assert status.persistence.pending == 0


@pytest.fixture
def market_data_service(app: FastAPI) -> Iterator[MarketDataService]:
    service = MarketDataService(MarketDataEventBus(), [FakeProvider("fake", [])])
    app.dependency_overrides[get_market_data_service] = lambda: service
    try:
        yield service
    finally:
        app.dependency_overrides.pop(get_market_data_service, None)


@pytest.mark.asyncio
async def test_status_endpoint_without_providers(client: AsyncClient) -> None:
    response = await client.get("/api/v1/market-data/status")

    assert response.status_code == 200
    assert response.json() == {"providers": [], "candles": None}


@pytest.mark.asyncio
async def test_status_endpoint_reports_provider_state(
    client: AsyncClient, market_data_service: MarketDataService
) -> None:
    response = await client.get("/api/v1/market-data/status")

    assert response.status_code == 200
    (provider,) = response.json()["providers"]
    assert provider["source"] == "fake"
    assert provider["state"] == "connected"
    assert provider["connected_since"] == "2026-01-05T10:00:00Z"


@pytest.mark.asyncio
async def test_status_endpoint_exposes_candle_input_backlog(
    client: AsyncClient, market_data_service: MarketDataService
) -> None:
    candles = MagicMock(spec=CandleAggregationService)
    candles.status.return_value = CandleAggregationStatus(
        timeframes=(TimeFrame.M1, TimeFrame.M5),
        allowed_lateness_seconds=5,
        dropped_input_events=0,
        observation_stalls=0,
        last_observation_stall_at=None,
        series=(),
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
        pending_input_events=2,
        unhandled_dropped_input_events=1,
    )
    market_data_service.candles = candles

    response = await client.get("/api/v1/market-data/status")
    assert response.status_code == 200
    status = response.json()["candles"]
    assert status["timeframes"] == ["1m", "5m"]
    assert status["pending_input_events"] == 2
    assert status["unhandled_dropped_input_events"] == 1
