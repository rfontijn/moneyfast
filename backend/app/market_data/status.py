"""Connection and per-market health snapshots reported by providers."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from app.domain.market import DataQuality, InstrumentId
from app.market_data.channels import MarketDataChannel


class ConnectionState(StrEnum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    SUBSCRIBING = "subscribing"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class SubscriptionState(StrEnum):
    PENDING = "pending"
    SUBSCRIBED = "subscribed"
    REJECTED = "rejected"
    UNKNOWN_MARKET = "unknown_market"
    INACTIVE_INSTRUMENT = "inactive_instrument"


class OrderBookSyncState(StrEnum):
    UNSYNCHRONIZED = "unsynchronized"
    AWAITING_SNAPSHOT = "awaiting_snapshot"
    SYNCHRONIZED = "synchronized"


class _StatusModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ChannelStatus(_StatusModel):
    channel: MarketDataChannel
    last_event_at: datetime | None
    last_received_at: datetime | None
    quality: DataQuality


class MarketDiagnostics(_StatusModel):
    invalid_messages: int = 0
    duplicate_events: int = 0
    out_of_order_events: int = 0
    order_book_resyncs: int = 0


class MarketStatus(_StatusModel):
    external_id: str
    instrument_id: InstrumentId | None
    subscription: SubscriptionState
    order_book: OrderBookSyncState | None
    channels: tuple[ChannelStatus, ...]
    diagnostics: MarketDiagnostics


class ProviderDiagnostics(_StatusModel):
    invalid_messages: int = 0
    unknown_messages: int = 0
    unexpected_market_messages: int = 0
    stale_snapshot_responses: int = 0
    provider_errors: int = 0


class ProviderStatus(_StatusModel):
    source: str
    state: ConnectionState
    connected_since: datetime | None
    last_message_at: datetime | None
    last_subscription_at: datetime | None
    reconnect_count: int
    last_error: str | None
    next_reconnect_at: datetime | None
    markets: tuple[MarketStatus, ...]
    diagnostics: ProviderDiagnostics
