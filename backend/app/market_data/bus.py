"""In-process fan-out of normalized market-data events.

Publishing never blocks a provider's receive loop: each subscriber has a
bounded queue, and events for a full queue are dropped and counted.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from app.market_data.events import MarketDataEvent

logger = logging.getLogger(__name__)


class MarketDataPublisher(Protocol):
    def publish(self, event: MarketDataEvent) -> None: ...


class MarketDataSubscription:
    def __init__(self, name: str, max_queue_size: int) -> None:
        self.name = name
        self.dropped = 0
        self._queue: asyncio.Queue[MarketDataEvent] = asyncio.Queue(maxsize=max_queue_size)

    async def get(self) -> MarketDataEvent:
        return await self._queue.get()

    def get_nowait(self) -> MarketDataEvent:
        return self._queue.get_nowait()

    def qsize(self) -> int:
        return self._queue.qsize()

    def _offer(self, event: MarketDataEvent) -> bool:
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True


class MarketDataEventBus:
    def __init__(self, default_queue_size: int = 10_000) -> None:
        self._default_queue_size = default_queue_size
        self._subscriptions: list[MarketDataSubscription] = []
        self.published = 0

    def publish(self, event: MarketDataEvent) -> None:
        self.published += 1
        for subscription in tuple(self._subscriptions):
            if not subscription._offer(event):
                # Log only the first drop and then every 1000th to avoid log floods.
                if subscription.dropped == 1 or subscription.dropped % 1000 == 0:
                    logger.warning(
                        "Market-data subscriber queue is full; dropping events",
                        extra={
                            "event": "market_data.subscriber_overflow",
                            "reason": subscription.name,
                            "count": subscription.dropped,
                        },
                    )

    def subscribe(self, name: str, max_queue_size: int | None = None) -> MarketDataSubscription:
        subscription = MarketDataSubscription(name, max_queue_size or self._default_queue_size)
        self._subscriptions.append(subscription)
        return subscription

    def unsubscribe(self, subscription: MarketDataSubscription) -> None:
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)

    @asynccontextmanager
    async def subscription(
        self, name: str, max_queue_size: int | None = None
    ) -> AsyncIterator[MarketDataSubscription]:
        subscription = self.subscribe(name, max_queue_size)
        try:
            yield subscription
        finally:
            self.unsubscribe(subscription)
