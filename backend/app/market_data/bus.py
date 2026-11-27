"""In-process fan-out of events.

Publishing never blocks the publisher: each subscriber has a bounded queue,
and events for a full queue are dropped and counted in ``dropped``, so a
subscriber can detect that it missed events.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from app.market_data.events import MarketDataEvent

logger = logging.getLogger(__name__)


class Publisher[E](Protocol):
    def publish(self, event: E, /) -> None: ...


class Subscription[E]:
    def __init__(self, name: str, max_queue_size: int) -> None:
        self.name = name
        self.dropped = 0
        self._queue: asyncio.Queue[E] = asyncio.Queue(maxsize=max_queue_size)

    async def get(self) -> E:
        return await self._queue.get()

    def get_nowait(self) -> E:
        return self._queue.get_nowait()

    def qsize(self) -> int:
        return self._queue.qsize()

    def _offer(self, event: E) -> bool:
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True


class EventBus[E]:
    def __init__(self, default_queue_size: int = 10_000) -> None:
        self._default_queue_size = default_queue_size
        self._subscriptions: list[Subscription[E]] = []
        self.published = 0

    def publish(self, event: E) -> None:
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

    def subscribe(self, name: str, max_queue_size: int | None = None) -> Subscription[E]:
        subscription = Subscription[E](name, max_queue_size or self._default_queue_size)
        self._subscriptions.append(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription[E]) -> None:
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)

    @asynccontextmanager
    async def subscription(
        self, name: str, max_queue_size: int | None = None
    ) -> AsyncIterator[Subscription[E]]:
        subscription = self.subscribe(name, max_queue_size)
        try:
            yield subscription
        finally:
            self.unsubscribe(subscription)


class MarketDataEventBus(EventBus[MarketDataEvent]):
    """Bus for normalized provider events."""


MarketDataPublisher = Publisher[MarketDataEvent]
MarketDataSubscription = Subscription[MarketDataEvent]
