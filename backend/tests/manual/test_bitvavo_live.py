"""Manual test against the public Bitvavo WebSocket API.

Skipped unless BITVAVO_LIVE_TEST=1. It uses only public channels, needs no
credentials and is not part of CI:

    BITVAVO_LIVE_TEST=1 python -m pytest tests/manual -m live -s
"""

import asyncio
import os

import pytest

from app.domain.market import DataQualityStatus, Instrument, MarketType
from app.market_data.bus import MarketDataEventBus
from app.market_data.channels import MarketDataChannel
from app.market_data.events import OrderBookUpdated, TickerReceived
from app.market_data.instrument_resolver import ResolvedMarkets
from app.market_data.providers.bitvavo import BitvavoAdapterConfig, BitvavoMarketDataAdapter
from app.market_data.status import ConnectionState, OrderBookSyncState, SubscriptionState
from app.market_data.transport import WebsocketsTransport

pytestmark = [
    pytest.mark.live,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.environ.get("BITVAVO_LIVE_TEST") != "1", reason="set BITVAVO_LIVE_TEST=1 to run"
    ),
]

MARKET = os.environ.get("BITVAVO_LIVE_MARKET", "BTC-EUR")


class InMemoryResolver:
    def __init__(self) -> None:
        base, quote = MARKET.split("-")
        self.instrument = Instrument(
            symbol=MARKET, base_asset=base, quote_asset=quote, market_type=MarketType.CRYPTO_SPOT
        )

    async def resolve(self, source: str, external_ids: tuple[str, ...]) -> ResolvedMarkets:
        return ResolvedMarkets({MARKET: self.instrument}, ())


async def test_public_market_data_stream() -> None:
    bus = MarketDataEventBus()
    events = bus.subscribe("live-test")
    adapter = BitvavoMarketDataAdapter(
        BitvavoAdapterConfig(markets=(MARKET,), order_book_depth=10),
        transport=WebsocketsTransport(),
        resolver=InMemoryResolver(),
        publisher=bus,
    )
    await adapter.start()
    try:
        seen: set[type] = set()
        async with asyncio.timeout(60):
            while not {TickerReceived, OrderBookUpdated} <= seen:
                seen.add(type(await events.get()))

        status = adapter.status()
        (market,) = status.markets
        print(status.model_dump_json(indent=2))
        assert status.state is ConnectionState.CONNECTED
        assert market.subscription is SubscriptionState.SUBSCRIBED
        assert market.order_book is OrderBookSyncState.SYNCHRONIZED
        quality = {c.channel: c.quality.status for c in market.channels}
        assert quality[MarketDataChannel.TICKER] is DataQualityStatus.CURRENT
        assert quality[MarketDataChannel.ORDER_BOOK] is DataQualityStatus.CURRENT
    finally:
        await adapter.stop()
    assert adapter.state is ConnectionState.STOPPED
