from typing import Protocol

from app.market_data.status import ProviderStatus


class MarketDataProvider(Protocol):
    """A realtime market-data source running as a background task."""

    @property
    def source(self) -> str: ...

    async def start(self) -> None:
        """Start the background connection; must not wait for the provider to connect."""

    async def stop(self) -> None:
        """Cancel the background connection and release its resources."""

    def status(self) -> ProviderStatus: ...
