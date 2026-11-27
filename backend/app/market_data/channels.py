from enum import StrEnum


class MarketDataChannel(StrEnum):
    """Generic realtime data streams a provider may offer."""

    TICKER = "ticker"
    TRADES = "trades"
    ORDER_BOOK = "order_book"
